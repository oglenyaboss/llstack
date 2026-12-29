import { describe, expect, test } from "bun:test";
import goalExtension from "../extensions/goal";

type Event = Record<string, unknown>;
type Handler = (event: Event, ctx: Event) => unknown;

let seq = 0;
function nextId(prefix: string) {
	seq += 1;
	return `${prefix}${seq}`;
}

function goalEntry(data: unknown) {
	return { id: nextId("g"), type: "custom", customType: "llstack-goal", data };
}

function goalSnapshot(overrides: Record<string, unknown> = {}) {
	return {
		objective: "ALPHA",
		status: "active",
		tokensUsed: 0,
		tokenBudget: null,
		...overrides,
	};
}

function assistantEntry(text: string, tokens: number, options: { tool?: boolean; usage?: Record<string, unknown> } = {}) {
	const usage = options.usage ?? { totalTokens: tokens, input: tokens, output: 0, cacheRead: 0, cacheWrite: 0 };
	return {
		id: nextId("a"),
		type: "message",
		message: {
			role: "assistant",
			content: options.tool ? [{ type: "toolCall", name: "bash", arguments: { command: "ls" } }] : [{ type: "text", text }],
			usage,
		},
	};
}

function createHarness() {
	const branch: Event[] = [];
	const handlers = new Map<string, Handler[]>();
	const tools = new Map<string, Event & { execute: (...args: unknown[]) => Promise<Event> }>();
	const commands = new Map<string, Event & { handler: (args: string, ctx: Event) => Promise<void> }>();
	const sent: Array<{ message: Event; options: Event }> = [];
	const notifications: Array<{ message: string; kind: string }> = [];
	const statuses: Array<[string, string | undefined]> = [];
	const state = {
		mode: "tui" as string,
		idle: true,
		pending: false,
		aborts: 0,
		waits: 0,
		activeTools: ["get_goal", "create_goal", "update_goal"],
	};
	const api = {
		branch,
		handlers,
		tools,
		commands,
		sent,
		notifications,
		statuses,
		state,
		on(name: string, handler: Handler) {
			handlers.set(name, [...(handlers.get(name) ?? []), handler]);
		},
		registerTool(tool: Event & { execute: (...args: unknown[]) => Promise<Event> }) {
			tools.set(String(tool.name), tool);
		},
		registerCommand(name: string, options: Event & { handler: (args: string, ctx: Event) => Promise<void> }) {
			commands.set(name, options);
		},
		sendMessage(message: Event, options: Event) {
			sent.push({ message, options });
			branch.push({ id: nextId("m"), type: "custom_message", ...message });
		},
		appendEntry(customType: string, data?: unknown) {
			branch.push({ id: nextId("g"), type: "custom", customType, data: data === undefined ? undefined : structuredClone(data) });
		},
		getActiveTools() {
			return [...state.activeTools];
		},
		makeCtx() {
			return {
				mode: state.mode,
				sessionManager: {
					getBranch: () => branch,
					getEntries: () => branch,
					getSessionId: () => "s1",
				},
				ui: {
					notify(message: string, kind = "info") {
						notifications.push({ message, kind });
					},
					setStatus(key: string, text: string | undefined) {
						statuses.push([key, text]);
					},
				},
				isIdle: () => state.idle,
				abort() {
					state.aborts += 1;
				},
				hasPendingMessages: () => state.pending,
				async waitForIdle() {
					state.waits += 1;
					state.idle = true;
				},
			};
		},
		async emit(name: string, event: Event, ctx?: Event) {
			const context = ctx ?? api.makeCtx();
			let result: unknown;
			for (const handler of handlers.get(name) ?? []) {
				const next = await handler(event, context);
				if (next !== undefined) result = next;
			}
			return result;
		},
		async runCommand(args: string, ctx?: Event) {
			const command = commands.get("goal");
			if (!command) throw new Error("goal command not registered");
			await command.handler(args, ctx ?? api.makeCtx());
		},
		async runTool(name: string, params: unknown, ctx?: Event) {
			const tool = tools.get(name);
			if (!tool) throw new Error(`tool ${name} not registered`);
			return tool.execute("call-1", params, undefined, undefined, ctx ?? api.makeCtx());
		},
		latestGoal() {
			for (let i = branch.length - 1; i >= 0; i--) {
				const entry = branch[i];
				if (entry?.type === "custom" && entry.customType === "llstack-goal") return entry.data as Record<string, unknown> | null;
			}
			return undefined;
		},
		goalEntries() {
			return branch.filter((entry) => entry.type === "custom" && entry.customType === "llstack-goal");
		},
		commitBoundaries(result: unknown) {
			const entries = (result as { entries?: Event[] } | undefined)?.entries;
			if (!Array.isArray(entries)) return;
			for (const entry of entries) branch.push({ id: nextId("d"), ...entry });
		},
	};
	goalExtension(api as never);
	return api;
}

function settleEvent(overrides: Record<string, unknown> = {}) {
	return {
		outcome: "completed",
		continue: false,
		entries: [],
		context: { pendingMessages: [], canContinue: false },
		...overrides,
	};
}

async function contextMessages(api: ReturnType<typeof createHarness>, messages: Event[]): Promise<Event[]> {
	const result = (await api.emit("context_with_system", { messages })) as { messages: Event[] } | undefined;
	return result?.messages ?? messages;
}

function asMessage(entry: Event): Event {
	return { role: "custom", customType: entry.customType, content: entry.content, display: entry.display ?? false, details: entry.details, timestamp: entry.timestamp ?? 1 };
}

async function renderedContent(api: ReturnType<typeof createHarness>, entry: Event): Promise<string> {
	const messages = await contextMessages(api, [asMessage(entry)]);
	return messages.map((m) => String(m.content ?? "")).join("\n");
}

function snapshotIds(api: ReturnType<typeof createHarness>): string[] {
	return api.goalEntries().map((entry) => String(entry.id));
}

function markerMessage(customType: string, snapshotId: string, action: string): Event {
	return { role: "custom", customType, content: "[Goal request]", display: false, details: { snapshotId, action }, timestamp: 1 };
}

describe("goal command lifecycle", () => {
	test("R1 create, refuse overwrite, edit supersedes, pause/resume/clear", async () => {
		const api = createHarness();
		await api.runCommand("Finish ALPHA");
		expect(api.latestGoal()).toMatchObject({ objective: "Finish ALPHA", status: "active", tokensUsed: 0, tokenBudget: null });
		expect(api.sent.length).toBe(1);
		expect(api.sent[0]?.options).toEqual({ triggerTurn: true });
		expect(api.sent[0]?.message.content).toBe("[Goal request]");
		expect(api.sent[0]?.message.content).not.toContain("Finish ALPHA");
		expect(api.sent[0]?.message.content).not.toContain("Pursue");
		expect(api.sent[0]?.message.details).toMatchObject({ action: "start", snapshotId: snapshotIds(api).at(-1) });
		expect(await renderedContent(api, api.sent[0]?.message ?? {})).toContain("Finish ALPHA");

		await api.runCommand("other");
		expect(api.latestGoal()).toMatchObject({ objective: "Finish ALPHA", status: "active" });
		expect(api.sent.length).toBe(1);
		expect(api.notifications.at(-1)?.kind).toBe("error");

		await api.runCommand("edit BETA");
		expect(api.latestGoal()).toMatchObject({ objective: "BETA", status: "active" });
		expect(api.sent.length).toBe(2);
		expect(api.sent[1]?.message.content).toBe("[Goal request]");
		expect(api.sent[1]?.message.details).toMatchObject({ action: "edit", snapshotId: snapshotIds(api).at(-1) });
		expect(await renderedContent(api, api.sent[1]?.message ?? {})).toContain("BETA");
		expect(await renderedContent(api, api.sent[1]?.message ?? {})).toContain("supersedes");

		await api.runCommand("pause");
		expect(api.latestGoal()).toMatchObject({ objective: "BETA", status: "paused" });
		expect(api.state.aborts).toBe(0);
		expect(api.sent.length).toBe(2);

		await api.runCommand("resume");
		expect(api.latestGoal()).toMatchObject({ objective: "BETA", status: "active" });
		expect(api.sent.length).toBe(3);

		await api.runCommand("clear");
		expect(api.latestGoal()).toBeNull();
		await api.runCommand("");
		expect(api.notifications.at(-1)?.message).toContain("No goal");
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
	});

	test("R1 pause while busy persists paused before aborting", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
		api.state.idle = false;
		await api.runCommand("pause");
		expect(api.latestGoal()).toMatchObject({ status: "paused" });
		expect(api.state.aborts).toBe(1);
		expect(api.notifications.at(-1)?.kind).toBe("info");
	});

	test("R1 invalid budgets and missing targets fail without mutation", async () => {
		const api = createHarness();
		for (const args of ["--budget 0 X", "--budget -3 X", "--budget abc X", "--budget 1.5 X", "--budget 99999999999999999999 X", "--budget=10 X", "--unknown X", "resume", "pause", "clear", "edit BETA", "edit"]) {
			await api.runCommand(args);
			expect(api.notifications.at(-1)?.kind).toBe("error");
		}
		expect(api.goalEntries().length).toBe(0);
		expect(api.sent.length).toBe(0);
	});

	test("R1 create is allowed again after completion", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ status: "complete" })]);
		await api.runCommand("Fresh start");
		expect(api.latestGoal()).toMatchObject({ objective: "Fresh start", status: "active" });
		expect(api.sent.length).toBe(1);
	});

	test("R1 edit on paused goal keeps status and does not steer; edit on complete is refused", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ status: "paused", tokensUsed: 7, tokenBudget: 50 })]);
		await api.runCommand("edit BETA");
		expect(api.latestGoal()).toEqual({ objective: "BETA", status: "paused", tokensUsed: 7, tokenBudget: 50 });
		expect(api.sent.length).toBe(0);

		const done = createHarness();
		branchSeed(done, [goalSnapshot({ status: "complete" })]);
		await done.runCommand("edit BETA");
		expect(done.latestGoal()).toMatchObject({ objective: "ALPHA", status: "complete" });
		expect(done.notifications.at(-1)?.kind).toBe("error");
	});

	test("R1 busy active edit aborts, waits, and restarts with the new objective", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
		api.state.idle = false;
		await api.runCommand("edit BETA");
		expect(api.state.aborts).toBe(1);
		expect(api.state.waits).toBe(1);
		expect(api.latestGoal()).toMatchObject({ objective: "BETA", status: "active" });
		expect(api.sent.length).toBe(1);
		expect(api.sent[0]?.message.content).toBe("[Goal request]");
		expect(await renderedContent(api, api.sent[0]?.message ?? {})).toContain("BETA");
	});
});

function branchSeed(api: ReturnType<typeof createHarness>, snapshots: Array<Record<string, unknown>>) {
	for (const snapshot of snapshots) api.branch.push(goalEntry(snapshot));
}

describe("goal tools", () => {
	test("R2 create_goal then get_goal is active without an extra trigger; update complete ends continuation", async () => {
		const api = createHarness();
		const created = await api.runTool("create_goal", { objective: "X" });
		expect(String((created.content as Array<Record<string, unknown>>)[0]?.text)).toContain("X");
		expect(api.sent.length).toBe(0);
		expect(api.latestGoal()).toMatchObject({ objective: "X", status: "active" });

		const got = await api.runTool("get_goal", {});
		expect(String((got.content as Array<Record<string, unknown>>)[0]?.text)).toContain("X");
		expect(got.details).toMatchObject({ objective: "X", status: "active" });
		expect(api.sent.length).toBe(0);

		const completed = await api.runTool("update_goal", { status: "complete" });
		expect(completed.details).toMatchObject({ objective: "X", status: "complete" });
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
	});

	test("R2 invalid tool operations are rejected without mutation", async () => {
		const api = createHarness();
		await expect(api.runTool("create_goal", { objective: "  " })).rejects.toThrow();
		await expect(api.runTool("create_goal", { objective: "X", token_budget: -1 })).rejects.toThrow();
		await expect(api.runTool("create_goal", { objective: "X", token_budget: 2.5 })).rejects.toThrow();
		await expect(api.runTool("get_goal", { objective: "X" })).rejects.toThrow();
		expect(api.goalEntries().length).toBe(0);

		await api.runTool("create_goal", { objective: "X" });
		const before = api.goalEntries().length;
		await expect(api.runTool("create_goal", { objective: "Y" })).rejects.toThrow();
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		await expect(api.runTool("update_goal", { status: "resumed" })).rejects.toThrow();
		await expect(api.runTool("update_goal", { status: "complete", objective: "Y" })).rejects.toThrow();
		expect(api.goalEntries().length).toBe(before);
		expect(api.latestGoal()).toMatchObject({ objective: "X", status: "active" });
	});

	test("R2 update_goal paused and blocked change only an active goal", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "X" });
		await expect(api.runTool("update_goal", { status: "paused" })).resolves.toMatchObject({ details: { status: "paused" } });
		await expect(api.runTool("update_goal", { status: "complete" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "paused" });
	});

	test("R2 tool schemas forbid extra properties", () => {
		const api = createHarness();
		for (const name of ["get_goal", "create_goal", "update_goal"]) {
			const params = api.tools.get(name)?.parameters as Record<string, unknown>;
			expect(params.type).toBe("object");
			expect(params.additionalProperties).toBe(false);
		}
		expect(api.tools.get("create_goal")?.executionMode).toBe("sequential");
		expect(api.tools.get("update_goal")?.executionMode).toBe("sequential");
		expect(api.tools.get("create_goal")?.promptGuidelines).toBeUndefined();
		expect(api.tools.get("update_goal")?.promptGuidelines).toBeUndefined();
		expect(String(api.commands.get("goal")?.description)).toContain("/goal [--budget N] <objective>");
	});
});

describe("auto-continuation at settle", () => {
	test("R3 completed settle preserves prior drafts and adds one hidden continuation", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
		api.branch.push(assistantEntry("working", 3, { tool: true }));
		const prior = { type: "custom_message", customType: "context-prune", content: "keep me", display: false };
		const result = (await api.emit("agent_before_settle", settleEvent({ entries: [prior] }))) as { entries: Event[]; continue: boolean };
		expect(result.continue).toBe(true);
		expect(result.entries.length).toBe(2);
		expect(result.entries[0]).toEqual(prior);
		const draft = result.entries[1];
		expect(draft?.type).toBe("custom_message");
		expect(draft?.customType).toBe("llstack-goal-continuation");
		expect(draft?.display).toBe(false);
		expect(draft?.content).toBe("[Goal request]");
		expect(draft?.content).not.toContain("ALPHA");
		expect(draft?.details).toMatchObject({ action: "continue", snapshotId: snapshotIds(api).at(-1) });
		const content = await renderedContent(api, draft ?? {});
		expect(content).toContain("ALPHA");
		expect(content.toLowerCase()).toContain("progress");
		expect(content.toLowerCase()).toContain("evidence");
	});

	test("R3 error, aborted, pending, and earlier-continue settles add nothing", async () => {
		const variants: Array<{ event?: Event; pending?: boolean }> = [
			{ event: settleEvent({ outcome: "error" }) },
			{ event: settleEvent({ outcome: "aborted" }) },
			{ event: settleEvent({ continue: true }) },
			{ event: settleEvent({ context: { pendingMessages: [{ role: "user", content: "hi" }], canContinue: true } }) },
			{ pending: true },
		];
		for (const variant of variants) {
			const api = createHarness();
			branchSeed(api, [goalSnapshot()]);
			api.branch.push(assistantEntry("done", 1));
			api.state.pending = variant.pending ?? false;
			expect(await api.emit("agent_before_settle", variant.event ?? settleEvent())).toBeUndefined();
			expect(api.goalEntries().length).toBe(1);
		}
	});

	test("R6 missing update_goal tool fails safe with no automatic request", async () => {
		const api = createHarness();
		api.state.activeTools = ["get_goal", "create_goal"];
		branchSeed(api, [goalSnapshot()]);
		api.branch.push(assistantEntry("done", 1));
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
	});
});

describe("context restoration", () => {
	test("R4 active goal before compaction is restored once into the next context", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
		api.branch.push({ id: "c1", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
		const messages: Event[] = [
			{ role: "compactionSummary", summary: "s", timestamp: 1 },
			{ role: "user", content: "hi" },
		];
		const patched = (await api.emit("context_with_system", { messages })) as { messages: Event[] };
		expect(patched.messages.length).toBe(3);
		expect(patched.messages[1]?.role).toBe("custom");
		expect(String(patched.messages[1]?.content)).toContain("ALPHA");
		const again = await api.emit("context_with_system", { messages: patched.messages });
		expect(again).toBeUndefined();
	});

	test("R4 switched or cleared branch yields only the current goal or none", async () => {
		const beta = createHarness();
		branchSeed(beta, [goalSnapshot({ objective: "ALPHA" }), goalSnapshot({ objective: "BETA" })]);
		beta.branch.push({ id: "c1", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
		const messages = [
			{ role: "compactionSummary", summary: "s", timestamp: 1 },
			{ role: "user", content: "hi" },
		];
		const patched = (await beta.emit("context_with_system", { messages })) as { messages: Event[] };
		const joined = patched.messages.map((m) => String(m.content ?? "")).join("\n");
		expect(joined).toContain("BETA");
		expect(joined).not.toContain("ALPHA");

		const cleared = createHarness();
		branchSeed(cleared, [goalSnapshot({ objective: "ALPHA" })]);
		cleared.branch.push(goalEntry(null));
		cleared.branch.push({ id: "c1", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
		expect(await cleared.emit("context_with_system", { messages })).toBeUndefined();
	});

	test("R4 session_start and session_tree refresh status without auto-starting", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
		await api.emit("session_start", {});
		expect(api.statuses.at(-1)?.[0]).toBe("goal");
		expect(String(api.statuses.at(-1)?.[1])).toContain("ALPHA");
		expect(api.sent.length).toBe(0);
		api.branch.push(goalEntry(null));
		await api.emit("session_tree", {});
		expect(api.statuses.at(-1)).toEqual(["goal", undefined]);
	});

	test("R4 invalid saved records are treated as no goal", async () => {
		const api = createHarness();
		branchSeed(api, [{ objective: 42, status: "weird", tokensUsed: -1, tokenBudget: "x" }]);
		await api.emit("session_start", {});
		expect(api.statuses.at(-1)).toEqual(["goal", undefined]);
		await api.runCommand("");
		expect(api.notifications.at(-1)?.message).toContain("No goal");
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
	});
});

describe("token accounting and budget", () => {
	test("R5 usage counts only active lead usage after the snapshot, with component fallback", async () => {
		const api = createHarness();
		api.branch.push(assistantEntry("before", 100));
		branchSeed(api, [goalSnapshot({ tokenBudget: 10 })]);
		api.branch.push(assistantEntry("work", 0, { usage: { input: 2, output: 3, cacheRead: 1, cacheWrite: 4 } }));
		const got = await api.runTool("get_goal", {});
		expect(got.details).toMatchObject({ tokensUsed: 10, tokenBudget: 10 });
	});

	test("R5 budget limit persists once with one wrap-up and no further continuation; resume needs a larger budget", async () => {
		const api = createHarness();
		await api.runCommand("--budget 10 X");
		api.branch.push(assistantEntry("step1", 4));
		const first = await api.emit("agent_before_settle", settleEvent());
		expect((first as { continue?: boolean })?.continue).toBe(true);
		api.commitBoundaries(first);

		api.branch.push(assistantEntry("step2", 6));
		const second = await api.emit("agent_before_settle", settleEvent());
		const result = second as { entries: Event[]; continue: boolean };
		expect(result.continue).toBe(true);
		expect(api.latestGoal()).toMatchObject({ status: "budget_limited", tokensUsed: 10, tokenBudget: 10 });
		const wrapups = result.entries.filter((e) => e.customType === "llstack-goal-wrapup");
		expect(wrapups.length).toBe(1);
		expect(wrapups[0]?.content).toBe("[Goal request]");
		expect(wrapups[0]?.details).toMatchObject({ action: "wrap" });
		api.commitBoundaries(second);

		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
		expect(api.goalEntries().filter((e) => (e.data as Event)?.status === "budget_limited").length).toBe(1);

		await api.runCommand("resume");
		expect(api.latestGoal()).toMatchObject({ status: "budget_limited" });
		expect(api.notifications.at(-1)?.kind).toBe("error");

		await api.runCommand("resume --budget 20");
		expect(api.latestGoal()).toMatchObject({ status: "active", tokensUsed: 10, tokenBudget: 20 });
		expect(api.sent.at(-1)?.message.content).toBe("[Goal request]");
		expect(await renderedContent(api, api.sent.at(-1)?.message ?? {})).toContain("X");
	});

	test("R5 resume at exhausted budget is refused without a new budget, even after abort-pause", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "X", tokenBudget: 10 })]);
		api.branch.push(assistantEntry("partial", 10));
		await api.emit("agent_settled", { aborted: true });
		expect(api.latestGoal()).toMatchObject({ status: "paused", tokensUsed: 10, tokenBudget: 10 });
		await api.runCommand("resume");
		expect(api.latestGoal()).toMatchObject({ status: "paused", tokensUsed: 10, tokenBudget: 10 });
		expect(api.notifications.at(-1)?.kind).toBe("error");
		expect(api.sent.length).toBe(0);
		await api.runCommand("resume --budget 20");
		expect(api.latestGoal()).toMatchObject({ status: "active", tokensUsed: 10, tokenBudget: 20 });
		expect(api.sent.at(-1)?.message.content).toBe("[Goal request]");
		expect(await renderedContent(api, api.sent.at(-1)?.message ?? {})).toContain("X");
	});

	test("R5 paused usage is excluded from the folded snapshot", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ tokenBudget: 100 })]);
		api.branch.push(assistantEntry("a", 4));
		await api.runCommand("pause");
		expect(api.latestGoal()).toMatchObject({ status: "paused", tokensUsed: 4 });
		api.branch.push(assistantEntry("unrelated", 50));
		const got = await api.runTool("get_goal", {});
		expect(got.details).toMatchObject({ tokensUsed: 4 });
	});
});

describe("runaway guards", () => {
	test("R6 aborted active run pauses and does not restart", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot()]);
		api.branch.push(assistantEntry("partial", 5));
		await api.emit("agent_settled", { aborted: true });
		expect(api.latestGoal()).toMatchObject({ status: "paused", tokensUsed: 5 });
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
		const messages = [
			{ role: "compactionSummary", summary: "s", timestamp: 1 },
			{ role: "user", content: "hi" },
		];
		expect(await api.emit("context_with_system", { messages })).toBeUndefined();
	});

	test("R6 three identical tool-free replies block; resume resets the audit", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot()]);
		for (let i = 0; i < 3; i++) {
			api.branch.push(assistantEntry("same reply", 1));
			const result = await api.emit("agent_before_settle", settleEvent());
			api.commitBoundaries(result);
			if (i < 2) expect(result).toBeDefined();
			else expect(result).toBeUndefined();
		}
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		expect(api.notifications.some((n) => n.message.includes("blocked"))).toBe(true);
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();

		await api.runCommand("resume");
		expect(api.latestGoal()).toMatchObject({ status: "active" });
		api.branch.push(assistantEntry("same reply", 1));
		const afterResume = await api.emit("agent_before_settle", settleEvent());
		expect((afterResume as { continue?: boolean })?.continue).toBe(true);
	});

	test("R6 tool work between identical replies resets the stall streak", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot()]);
		api.branch.push(assistantEntry("same", 1));
		const first = await api.emit("agent_before_settle", settleEvent());
		api.commitBoundaries(first);
		api.branch.push(assistantEntry("working", 1, { tool: true }));
		api.branch.push(assistantEntry("same", 1));
		const result = await api.emit("agent_before_settle", settleEvent());
		expect((result as { continue?: boolean })?.continue).toBe(true);
		expect(api.latestGoal()).toMatchObject({ status: "active" });
	});

	test("HD RPC sessions skip registration entirely; ordinary RPC registers", () => {
		const originalArgv = process.argv;
		try {
			process.argv = ["bun", "test", "--mode", "rpc", "--session", "/home/u/agent/pi-sessions/worker/session.jsonl"];
			const hd = createHarness();
			expect(hd.tools.size).toBe(0);
			expect(hd.commands.size).toBe(0);
			expect(hd.handlers.size).toBe(0);

			process.argv = ["bun", "test", "--mode", "rpc", "--session", "/tmp/session.jsonl"];
			const rpc = createHarness();
			expect(rpc.tools.size).toBe(3);
			expect(rpc.commands.has("goal")).toBe(true);
		} finally {
			process.argv = originalArgv;
		}
	});
});

function customMsg(customType: string, content: string): Event {
	return { role: "custom", customType, content, display: false, timestamp: 1 };
}

const CONTINUATION = "llstack-goal-continuation";
const WRAPUP = "llstack-goal-wrapup";

describe("context projection purity", () => {
	test("R4 active keeps every current steering marker, strips superseded, preserves unrelated, writes nothing", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
		const [snap] = snapshotIds(api);
		const branchBefore = api.branch.length;
		const messages: Event[] = [
			{ role: "user", content: "first" },
			markerMessage(CONTINUATION, "old-snapshot", "continue"),
			customMsg("other-ext", "keep me"),
			markerMessage(CONTINUATION, snap ?? "", "continue"),
			{ role: "assistant", content: [{ type: "text", text: "working" }] },
			markerMessage(CONTINUATION, snap ?? "", "continue"),
			{ role: "user", content: "next" },
		];
		const patched = (await api.emit("context_with_system", { messages })) as { messages: Event[] };
		const own = patched.messages.filter((m) => m.role === "custom" && m.customType === CONTINUATION);
		expect(own.length).toBe(2);
		expect(patched.messages.indexOf(own[0] as Event)).toBe(2);
		expect(patched.messages.indexOf(own[1] as Event)).toBe(4);
		for (const marker of own) {
			expect(String(marker.content)).toContain("ALPHA");
			expect(String(marker.content)).toContain("Continue the active goal.");
		}
		const joined = patched.messages.map((m) => String(m.content ?? "")).join("\n");
		expect(joined).toContain("keep me");
		expect(joined).not.toContain("old-snapshot");
		expect(patched.messages[0]).toEqual(messages[0]);
		expect(api.sent.length).toBe(0);
		expect(api.branch.length).toBe(branchBefore);
		expect(await api.emit("context_with_system", { messages: patched.messages })).toBeUndefined();
		expect(await contextMessages(api, patched.messages)).toEqual(patched.messages);
	});

	test("R4 edit context keeps only BETA steering over ALPHA", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" }), goalSnapshot({ objective: "BETA" })]);
		const [alphaSnap, betaSnap] = snapshotIds(api);
		const messages: Event[] = [
			markerMessage(CONTINUATION, alphaSnap ?? "", "start"),
			customMsg("other-ext", "keep"),
			markerMessage(CONTINUATION, betaSnap ?? "", "edit"),
		];
		const patched = (await api.emit("context_with_system", { messages })) as { messages: Event[] };
		const joined = patched.messages.map((m) => String(m.content ?? "")).join("\n");
		expect(joined).toContain("BETA");
		expect(joined).not.toContain("ALPHA");
		expect(joined).toContain("keep");
		expect(api.sent.length).toBe(0);
	});

	test("R4 paused, blocked, complete, and cleared suppress all own steering", async () => {
		for (const status of ["paused", "blocked", "complete"] as const) {
			const api = createHarness();
			branchSeed(api, [goalSnapshot({ status })]);
			const [snap] = snapshotIds(api);
			const messages: Event[] = [
				markerMessage(CONTINUATION, snap ?? "", "continue"),
				markerMessage(WRAPUP, snap ?? "", "wrap"),
				customMsg("other-ext", "keep"),
				{ role: "user", content: "hi" },
			];
			const patched = (await api.emit("context_with_system", { messages })) as { messages: Event[] };
			const joined = patched.messages.map((m) => String(m.content ?? "")).join("\n");
			expect(joined).not.toContain("ALPHA");
			expect(joined).not.toContain("wrap");
			expect(joined).toContain("keep");
			expect(api.sent.length).toBe(0);
		}
		const cleared = createHarness();
		branchSeed(cleared, [goalSnapshot()]);
		const [clearedSnap] = snapshotIds(cleared);
		cleared.branch.push(goalEntry(null));
		const messages: Event[] = [markerMessage(CONTINUATION, clearedSnap ?? "", "continue"), { role: "user", content: "hi" }];
		const patched = (await cleared.emit("context_with_system", { messages })) as { messages: Event[] };
		expect(patched.messages.map((m) => String(m.content ?? "")).join("\n")).not.toContain("ALPHA");
	});

	test("R4 budget_limited shows wrap-up only until the next user turn", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ status: "budget_limited" })]);
		const [snap] = snapshotIds(api);
		const fresh: Event[] = [{ role: "user", content: "before" }, markerMessage(WRAPUP, snap ?? "", "wrap")];
		const keptMessages = await contextMessages(api, fresh);
		expect(keptMessages.map((m) => String(m.content ?? "")).join("\n")).toContain("budget_limited");
		expect(await contextMessages(api, keptMessages)).toEqual(keptMessages);
		const afterUser: Event[] = [markerMessage(WRAPUP, snap ?? "", "wrap"), { role: "user", content: "unrelated" }];
		const dropped = await contextMessages(api, afterUser);
		expect(dropped.length).toBe(1);
		expect(String(dropped[0]?.content)).toBe("unrelated");
		const afterAssistant: Event[] = [markerMessage(WRAPUP, snap ?? "", "wrap"), { role: "assistant", content: [{ type: "text", text: "reply" }] }, customMsg("other-ext", "separate job")];
		const expired = await contextMessages(api, afterAssistant);
		const expiredJoined = expired.map((m) => String(m.content ?? "")).join("\n");
		expect(expiredJoined).not.toContain("budget_limited");
		expect(expiredJoined).toContain("separate job");
		expect(expired.some((m) => m.role === "assistant")).toBe(true);
		expect(api.sent.length).toBe(0);
	});

	test("R4 transient objective is short, pure, deterministic, and never splits a tool call/result pair", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
		const branchBefore = api.branch.length;
		const withoutCompaction: Event[] = [
			{ role: "assistant", content: [{ type: "toolCall", name: "bash", arguments: {} }] },
			{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok" }] },
			{ role: "user", content: "keep going" },
		];
		expect(await api.emit("context_with_system", { messages: withoutCompaction })).toBeUndefined();
		expect(api.sent.length).toBe(0);
		expect(api.branch.length).toBe(branchBefore);

		api.branch.push({ id: "c-transient", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
		const branchBeforeRestore = api.branch.length;
		const withToolPair: Event[] = [
			{ role: "compactionSummary", summary: "s", timestamp: 42 },
			{ role: "assistant", content: [{ type: "toolCall", name: "bash", arguments: {} }] },
			{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok" }] },
			{ role: "user", content: "keep going" },
		];
		const patched = (await api.emit("context_with_system", { messages: withToolPair })) as { messages: Event[] };
		expect(patched.messages.length).toBe(5);
		expect(patched.messages[1]?.role).toBe("custom");
		expect(patched.messages[1]?.timestamp).toBe(42);
		expect(patched.messages[2]?.role).toBe("assistant");
		expect(patched.messages[3]?.role).toBe("toolResult");
		expect(String(patched.messages[1]?.content)).toContain("ALPHA");
		expect(String(patched.messages[1]?.content).length).toBeLessThan(400);
		expect(String(patched.messages[1]?.content)).not.toContain("Tokens used");
		expect(await api.emit("context_with_system", { messages: patched.messages })).toBeUndefined();
		expect(await contextMessages(api, patched.messages)).toEqual(patched.messages);

		const withImmediateResult: Event[] = [
			{ role: "compactionSummary", summary: "s", timestamp: 42 },
			{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok" }] },
			{ role: "user", content: "keep going" },
		];
		const patchedImmediate = (await api.emit("context_with_system", { messages: withImmediateResult })) as { messages: Event[] };
		expect(patchedImmediate.messages.length).toBe(4);
		expect(patchedImmediate.messages[1]?.role).toBe("toolResult");
		expect(patchedImmediate.messages[2]?.role).toBe("custom");
		expect(patchedImmediate.messages[2]?.timestamp).toBe(42);
		expect(String(patchedImmediate.messages[2]?.content)).toContain("ALPHA");
		expect(String(patchedImmediate.messages[2]?.content).length).toBeLessThan(400);
		expect(await api.emit("context_with_system", { messages: patchedImmediate.messages })).toBeUndefined();
		expect(api.sent.length).toBe(0);
		expect(api.branch.length).toBe(branchBeforeRestore);
	});

	test("R4 active leading marker stays in place; stripped leading marker before assistant gets a neutral user boundary", async () => {
		const api = createHarness();
		await api.runCommand("ALPHA");
		const sentMessage = api.sent[0]?.message;
		const [snap] = snapshotIds(api);
		const first: Event = { role: "custom", customType: sentMessage?.customType, content: sentMessage?.content, display: false, details: sentMessage?.details, timestamp: 111 };
		const assistant: Event = { role: "assistant", content: [{ type: "text", text: "working" }], timestamp: 222 };
		const continuation: Event = { ...markerMessage(CONTINUATION, snap ?? "", "continue"), timestamp: 333 };
		const branchBefore = api.branch.length;
		const messages: Event[] = [first, assistant, continuation];
		const patched = (await api.emit("context_with_system", { messages })) as { messages: Event[] };
		expect(patched.messages[0]?.role).toBe("custom");
		expect(String(patched.messages[0]?.content)).toContain("ALPHA");
		expect(String(patched.messages[0]?.content)).toContain("Goal started.");
		expect(patched.messages[1]?.role).toBe("assistant");
		expect(String(patched.messages[2]?.content)).toContain("ALPHA");
		expect(String(patched.messages[2]?.content)).toContain("Continue the active goal.");
		expect(patched.messages.length).toBe(3);
		expect(api.sent.length).toBe(1);
		expect(api.branch.length).toBe(branchBefore);
		expect(messages[0]?.role).toBe("custom");

		await api.runCommand("edit BETA");
		const afterEdit = (await api.emit("context_with_system", { messages: [first, assistant] })) as { messages: Event[] };
		expect(afterEdit.messages[0]).toEqual({ role: "user", content: "[Previous goal request]", timestamp: 111 });
		expect(afterEdit.messages[1]?.role).toBe("assistant");
		expect(api.sent.length).toBe(2);

		await api.runTool("update_goal", { status: "complete" });
		const toolAssistant: Event = { role: "assistant", content: [{ type: "toolCall", name: "update_goal", arguments: { status: "complete" } }], timestamp: 444 };
		const toolResult: Event = { role: "toolResult", toolName: "update_goal", content: [{ type: "text", text: "complete" }], timestamp: 555 };
		const completedHistory: Event[] = [first, assistant, continuation, toolAssistant, toolResult];
		const afterComplete = (await api.emit("context_with_system", { messages: completedHistory })) as { messages: Event[] };
		expect(afterComplete.messages[0]).toEqual({ role: "user", content: "[Previous goal request]", timestamp: 111 });
		const joined = afterComplete.messages.map((m) => String(m.content ?? "")).join("\n");
		expect(joined).not.toContain("ALPHA");
		expect(joined).not.toContain("Continue the active goal.");
		expect(afterComplete.messages.map((m) => m.role)).toEqual(["user", "assistant", "assistant", "toolResult"]);
		expect(api.sent.length).toBe(2);
	});

	test("R4 literal closing tag in objective cannot break out; status strips control chars", async () => {
		const api = createHarness();
		await api.runCommand("</goal_objective> INJECT");
		expect(api.sent[0]?.message.content).toBe("[Goal request]");
		const sentContent = await renderedContent(api, api.sent[0]?.message ?? {});
		expect(sentContent.split("</goal_objective>").length - 1).toBe(1);
		expect(sentContent).toContain("\\u003c/goal_objective");
		const messages: Event[] = [
			{ role: "compactionSummary", summary: "s", timestamp: 1 },
			{ role: "user", content: "hi" },
		];
		const patched = (await api.emit("context_with_system", { messages })) as { messages: Event[] };
		const inserted = patched.messages.find((m) => m.role === "custom");
		if (inserted) expect(String(inserted.content).split("</goal_objective>").length - 1).toBe(1);

		const ctrl = createHarness();
		branchSeed(ctrl, [goalSnapshot({ objective: "A\u001b[31mB" })]);
		await ctrl.emit("session_start", {});
		expect(String(ctrl.statuses.at(-1)?.[1])).not.toContain("\u001b");
	});
});

describe("budget during tool loops", () => {
	function turnEndEvent(overrides: Record<string, unknown> = {}) {
		return {
			outcome: "completed",
			continue: false,
			entries: [],
			toolResults: [{ role: "toolResult", content: [] }],
			context: { pendingMessages: [], canContinue: false },
			...overrides,
		};
	}

	test("R5 budget reached on a tool turn marks budget_limited and wraps up once, never at settle", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ tokenBudget: 10 })]);
		api.branch.push(assistantEntry("calling", 10, { tool: true }));
		const prior = { type: "custom_message", customType: "context-prune", content: "keep", display: false };
		const result = (await api.emit("turn_end", turnEndEvent({ entries: [prior] }))) as { entries: Event[]; continue: boolean };
		expect(result).toBeDefined();
		expect(result.entries[0]).toEqual(prior);
		const wrap = result.entries.find((e) => e.customType === WRAPUP);
		expect(wrap).toBeDefined();
		expect(wrap?.content).toBe("[Goal request]");
		expect(wrap?.details).toMatchObject({ action: "wrap" });
		expect(api.latestGoal()).toMatchObject({ status: "budget_limited", tokensUsed: 10 });
		api.commitBoundaries(result);
		const renderedWrap = await renderedContent(api, wrap ?? {});
		expect(renderedWrap).toContain("budget_limited");
		expect(renderedWrap).not.toContain("update_goal");
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
		expect(api.goalEntries().filter((e) => (e.data as Event)?.status === "budget_limited").length).toBe(1);
	});

	test("R5 budget on turn_end limits while pending without forcing a run; aborted adds nothing", async () => {
		const pendingApi = createHarness();
		branchSeed(pendingApi, [goalSnapshot({ tokenBudget: 10 })]);
		pendingApi.branch.push(assistantEntry("calling", 10, { tool: true }));
		pendingApi.state.pending = true;
		const pendingResult = (await pendingApi.emit("turn_end", turnEndEvent())) as { entries: Event[]; continue: boolean };
		expect(pendingResult).toBeDefined();
		expect(pendingResult.continue).toBe(false);
		expect(pendingResult.entries.filter((e) => e.customType === WRAPUP).length).toBe(1);
		expect(pendingResult.entries.find((e) => e.customType === WRAPUP)?.content).toBe("[Goal request]");
		expect(pendingApi.latestGoal()).toMatchObject({ status: "budget_limited", tokensUsed: 10 });
		expect(pendingApi.state.pending).toBe(true);

		const abortedApi = createHarness();
		branchSeed(abortedApi, [goalSnapshot({ tokenBudget: 10 })]);
		abortedApi.branch.push(assistantEntry("calling", 10, { tool: true }));
		expect(await abortedApi.emit("turn_end", turnEndEvent({ outcome: "aborted" }))).toBeUndefined();
		expect(abortedApi.latestGoal()).toMatchObject({ status: "active" });
	});

	test("R2 update_goal cannot convert a budget_limited goal", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ status: "budget_limited", tokensUsed: 10, tokenBudget: 10 })]);
		await expect(api.runTool("update_goal", { status: "complete" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "budget_limited" });
	});

	test("R1 resume announces a fresh blocked audit", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ status: "blocked" })]);
		await api.runCommand("resume");
		expect(api.sent.at(-1)?.message.content).toBe("[Goal request]");
		expect(await renderedContent(api, api.sent.at(-1)?.message ?? {})).toContain("fresh blocked audit");
	});
});

describe("busy edit and busy start/resume", () => {
	test("R1 pause during a busy edit is not overwritten; edit is discarded", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
		api.state.idle = false;
		const ctx = api.makeCtx();
		ctx.waitForIdle = async () => {
			api.branch.push(goalEntry(goalSnapshot({ objective: "ALPHA", status: "paused", tokensUsed: 3 })));
			api.state.idle = true;
		};
		await api.runCommand("edit BETA", ctx);
		expect(api.state.aborts).toBe(1);
		expect(api.latestGoal()).toMatchObject({ objective: "ALPHA", status: "paused", tokensUsed: 3 });
		expect(api.sent.length).toBe(0);
		expect(api.notifications.at(-1)?.kind).toBe("error");
		expect(api.notifications.at(-1)?.message.toLowerCase()).toContain("discarded");
	});

	test("R1 busy start and busy resume do not overlap another run", async () => {
		const api = createHarness();
		api.state.idle = false;
		await api.runCommand("NEW GOAL");
		expect(api.goalEntries().length).toBe(0);
		expect(api.sent.length).toBe(0);
		expect(api.notifications.at(-1)?.kind).toBe("error");

		const paused = createHarness();
		branchSeed(paused, [goalSnapshot({ status: "paused" })]);
		paused.state.idle = false;
		await paused.runCommand("resume");
		expect(paused.latestGoal()).toMatchObject({ status: "paused" });
		expect(paused.sent.length).toBe(0);
		expect(paused.notifications.at(-1)?.kind).toBe("error");
	});
});

describe("review repairs", () => {
	function toolTurnEvent(overrides: Record<string, unknown> = {}) {
		return { outcome: "completed", continue: false, entries: [], toolResults: [{ role: "toolResult", content: [] }], context: { pendingMessages: [], canContinue: false }, ...overrides };
	}

	test("R1 cleared goal persists no objective or imperative steering", async () => {
		const api = createHarness();
		await api.runCommand("SCRUB-ME");
		const sentMessage = api.sent[0]?.message ?? {};
		expect(sentMessage.content).toBe("[Goal request]");
		const active = await renderedContent(api, sentMessage);
		expect(active).toContain("SCRUB-ME");
		expect(active).toContain("Pursue");
		await api.runCommand("clear");
		const persisted = api.branch.filter((e) => e.type === "custom_message" && e.customType === CONTINUATION);
		expect(persisted.length).toBe(1);
		expect(String(persisted[0]?.content)).not.toContain("SCRUB-ME");
		expect(String(persisted[0]?.content)).not.toContain("Pursue");
		const clearedMessages = await contextMessages(api, [asMessage(sentMessage), { role: "user", content: "hi" }]);
		const joined = clearedMessages.map((m) => String(m.content ?? "")).join("\n");
		expect(joined).not.toContain("SCRUB-ME");
		expect(joined).not.toContain("Pursue");
	});

	test("R2 one pending follow-up cannot bypass budget over five tool turns", async () => {
		const api = createHarness();
		await api.runCommand("--budget 10 X");
		api.state.pending = true;
		let wraps = 0;
		for (let i = 0; i < 5; i++) {
			api.branch.push(assistantEntry("calling", 10, { tool: true }));
			const result = (await api.emit("turn_end", toolTurnEvent())) as { entries: Event[]; continue: boolean } | undefined;
			if (result) {
				expect(result.continue).toBe(false);
				wraps += result.entries.filter((e) => e.customType === WRAPUP).length;
				api.commitBoundaries(result);
			}
		}
		expect(wraps).toBe(1);
		expect(api.state.pending).toBe(true);
		const got = await api.runTool("get_goal", {});
		expect(got.details).toMatchObject({ status: "budget_limited", tokensUsed: 10, tokenBudget: 10 });
		expect(api.sent.length).toBe(1);
	});

	test("R3 pause while busy folds usage reported during abort", async () => {
		const api = createHarness();
		await api.runCommand("--budget 10 X");
		api.state.idle = false;
		const ctx = api.makeCtx();
		ctx.abort = () => {
			api.state.aborts += 1;
			api.branch.push(assistantEntry("partial", 10));
		};
		await api.runCommand("pause", ctx);
		expect(api.latestGoal()).toMatchObject({ status: "paused", tokensUsed: 10, tokenBudget: 10 });
		await api.runCommand("resume");
		expect(api.latestGoal()).toMatchObject({ status: "paused", tokensUsed: 10 });
		expect(api.notifications.at(-1)?.kind).toBe("error");
		expect(api.sent.length).toBe(1);
		api.branch.push(assistantEntry("unrelated", 50));
		const got = await api.runTool("get_goal", {});
		expect(got.details).toMatchObject({ tokensUsed: 10 });
	});

	test("R4 busy edit cannot restart an exhausted goal", async () => {
		const api = createHarness();
		await api.runCommand("--budget 10 X");
		api.state.idle = false;
		const ctx = api.makeCtx();
		ctx.waitForIdle = async () => {
			api.branch.push(assistantEntry("partial", 10));
			api.state.idle = true;
		};
		await api.runCommand("edit Y", ctx);
		expect(api.latestGoal()).toMatchObject({ objective: "Y", status: "budget_limited", tokensUsed: 10, tokenBudget: 10 });
		expect(api.sent.length).toBe(1);
		expect(api.notifications.at(-1)?.message).toContain("resume --budget");
	});

	test("R4 idle edit cannot restart an exhausted goal", async () => {
		const api = createHarness();
		branchSeed(api, [goalSnapshot({ objective: "X", tokenBudget: 10 })]);
		api.branch.push(assistantEntry("work", 10));
		await api.runCommand("edit Y");
		expect(api.latestGoal()).toMatchObject({ objective: "Y", status: "budget_limited", tokensUsed: 10, tokenBudget: 10 });
		expect(api.sent.length).toBe(0);
		expect(api.notifications.at(-1)?.message).toContain("resume --budget");
	});

	test("R6 recreated same objective never inherits stale start or budget", async () => {
		const api = createHarness();
		await api.runCommand("--budget 10 X");
		const staleMessage = asMessage(api.sent[0]?.message ?? {});
		api.branch.push(assistantEntry("work", 3));
		await api.runCommand("clear");
		const created = await api.runTool("create_goal", { objective: "X", token_budget: 1000 });
		const messages: Event[] = [
			staleMessage,
			{ role: "user", content: "new goal X with 1000 tokens" },
			{ role: "assistant", content: [{ type: "toolCall", name: "create_goal", arguments: { objective: "X", token_budget: 1000 } }] },
			{ role: "toolResult", toolName: "create_goal", content: created.content },
		];
		const rendered = await contextMessages(api, messages);
		const textOf = (list: Event[]) =>
			list
				.map((m) =>
					Array.isArray(m.content)
						? (m.content as Array<Record<string, unknown>>).map((block) => (block.type === "text" ? String(block.text ?? "") : "")).join("")
						: String(m.content ?? ""),
				)
				.join("\n");
		const joined = textOf(rendered);
		expect(joined).toContain("Token budget: 1000");
		expect(joined).not.toContain("token budget: 10.");
		expect(joined).not.toContain("Token budget: 10.");
		expect(rendered.some((m) => m.role === "custom" && m.customType === CONTINUATION)).toBe(false);

		api.branch.push({ id: "c-recreated", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
		const compacted: Event[] = [
			{ role: "compactionSummary", summary: "s", timestamp: 9 },
			{ role: "user", content: "hi" },
		];
		const restored = (await api.emit("context_with_system", { messages: compacted })) as { messages: Event[] };
		const restore = restored.messages.find((m) => m.role === "custom" && m.customType === CONTINUATION);
		expect(restore).toBeDefined();
		expect(String(restore?.content)).toContain("Token budget: 1000.");
		expect(String(restore?.content)).not.toContain("10.");
		expect(String(restore?.content)).not.toContain("Tokens used");
	});
});

describe("blocked reply resume", () => {
	function seedBlocked(api: ReturnType<typeof createHarness>, overrides: Record<string, unknown> = {}) {
		branchSeed(api, [goalSnapshot({ objective: "ship", status: "blocked", tokensUsed: 12, tokenBudget: 100, ...overrides })]);
	}

	function sessionCtx(api: ReturnType<typeof createHarness>, id: string) {
		const ctx = api.makeCtx();
		ctx.sessionManager.getSessionId = () => id;
		return ctx;
	}

	async function interactiveInput(api: ReturnType<typeof createHarness>, text: string, ctx?: Event, streamingBehavior?: string) {
		await api.emit("input", { text, source: "interactive", streamingBehavior }, ctx);
	}

	async function deliverUser(api: ReturnType<typeof createHarness>, content: unknown, ctx?: Event) {
		await api.emit("message_end", { message: { role: "user", content } }, ctx);
	}

	async function deliveredReply(api: ReturnType<typeof createHarness>, text: string, ctx?: Event) {
		await interactiveInput(api, text, ctx);
		await deliverUser(api, text, ctx);
	}

	test("blocked reply R1: delivered interactive answer resumes only on explicit update_goal active, preserving state, then completes", async () => {
		const api = createHarness();
		seedBlocked(api);
		await api.emit("agent_start", {});
		await interactiveInput(api, "да, мержи", undefined, "steer");
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		await deliverUser(api, [{ type: "text", text: "да, мержи" }]);
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		expect(api.sent.length).toBe(0);
		expect(api.state.aborts).toBe(0);

		const resumed = await api.runTool("update_goal", { status: "active" });
		expect(resumed.details).toMatchObject({ objective: "ship", status: "active", tokensUsed: 12, tokenBudget: 100 });
		expect(api.latestGoal()).toMatchObject({ objective: "ship", status: "active", tokensUsed: 12, tokenBudget: 100 });
		expect(api.sent.length).toBe(0);
		expect(api.state.aborts).toBe(0);

		api.branch.push(assistantEntry("same reply", 1));
		const settle = await api.emit("agent_before_settle", settleEvent());
		expect((settle as { continue?: boolean })?.continue).toBe(true);
		api.commitBoundaries(settle);

		const completed = await api.runTool("update_goal", { status: "complete" });
		expect(completed.details).toMatchObject({ objective: "ship", status: "complete" });
	});

	test("blocked reply R2: no answer, pending-only, non-interactive sources, synthetic delivery and stale pre-block answer are rejected", async () => {
		const noAnswer = createHarness();
		seedBlocked(noAnswer);
		await expect(noAnswer.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(noAnswer.latestGoal()).toMatchObject({ status: "blocked" });
		await noAnswer.runCommand("resume");
		expect(noAnswer.latestGoal()).toMatchObject({ status: "active" });

		const pendingOnly = createHarness();
		seedBlocked(pendingOnly);
		await interactiveInput(pendingOnly, "да, мержи");
		await expect(pendingOnly.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(pendingOnly.latestGoal()).toMatchObject({ status: "blocked" });

		for (const source of ["extension", "rpc"]) {
			const api = createHarness();
			seedBlocked(api);
			await api.emit("input", { text: "да, мержи", source });
			await deliverUser(api, "да, мержи");
			await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
			expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		}

		const synthetic = createHarness();
		seedBlocked(synthetic);
		await interactiveInput(synthetic, "да, мержи");
		await synthetic.emit("message_end", { message: { role: "custom", customType: "other-ext", content: "да, мержи", display: true } });
		await expect(synthetic.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(synthetic.latestGoal()).toMatchObject({ status: "blocked" });

		const toolDelivered = createHarness();
		seedBlocked(toolDelivered);
		await interactiveInput(toolDelivered, "да, мержи");
		await toolDelivered.emit("message_end", { message: { role: "toolResult", toolName: "bash", content: [{ type: "text", text: "да, мержи" }] } });
		await expect(toolDelivered.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(toolDelivered.latestGoal()).toMatchObject({ status: "blocked" });

		const stale = createHarness();
		branchSeed(stale, [goalSnapshot({ objective: "ship", status: "active", tokensUsed: 12, tokenBudget: 100 })]);
		await deliveredReply(stale, "да, мержи");
		branchSeed(stale, [goalSnapshot({ objective: "ship", status: "blocked", tokensUsed: 12, tokenBudget: 100 })]);
		await expect(stale.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(stale.latestGoal()).toMatchObject({ status: "blocked" });
	});

	test("blocked reply R2: grant is consumed; a second block needs a fresh answer", async () => {
		const api = createHarness();
		seedBlocked(api);
		await deliveredReply(api, "да, мержи");
		await expect(api.runTool("update_goal", { status: "active" })).resolves.toMatchObject({ details: { status: "active" } });
		await api.runTool("update_goal", { status: "blocked" });
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		await deliveredReply(api, "да, мержи теперь");
		await expect(api.runTool("update_goal", { status: "active" })).resolves.toMatchObject({ details: { objective: "ship", status: "active", tokensUsed: 12, tokenBudget: 100 } });
	});

	test("blocked reply R2: grant does not survive a later run or a different session", async () => {
		const settled = createHarness();
		seedBlocked(settled);
		await settled.emit("agent_start", {});
		await deliveredReply(settled, "да, мержи");
		await settled.emit("agent_settled", {});
		await settled.emit("agent_start", {});
		await settled.emit("message_end", { message: { role: "custom", customType: CONTINUATION, content: "[Goal request]", display: false } });
		await expect(settled.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(settled.latestGoal()).toMatchObject({ status: "blocked" });

		const laterStart = createHarness();
		seedBlocked(laterStart);
		await laterStart.emit("agent_start", {});
		await deliveredReply(laterStart, "да, мержи");
		await laterStart.emit("agent_start", {});
		await expect(laterStart.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(laterStart.latestGoal()).toMatchObject({ status: "blocked" });

		const otherSession = createHarness();
		seedBlocked(otherSession);
		await deliveredReply(otherSession, "да, мержи", sessionCtx(otherSession, "s2"));
		await expect(otherSession.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(otherSession.latestGoal()).toMatchObject({ status: "blocked" });
		await expect(otherSession.runTool("update_goal", { status: "active" }, sessionCtx(otherSession, "s2"))).resolves.toMatchObject({ details: { status: "active" } });
	});

	test("blocked reply latest source: extension input supersedes pending interactive; synthetic delivery does not resume", async () => {
		const api = createHarness();
		seedBlocked(api);
		await interactiveInput(api, "да, мержи");
		await api.emit("input", { text: "да, мержи", source: "extension" });
		await deliverUser(api, "да, мержи");
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
	});

	test("blocked reply latest source: delivered interactive grant is invalidated by a newer input or user delivery", async () => {
		const byDelivery = createHarness();
		seedBlocked(byDelivery);
		await deliveredReply(byDelivery, "да, мержи");
		await deliverUser(byDelivery, "стоп");
		await expect(byDelivery.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(byDelivery.latestGoal()).toMatchObject({ status: "blocked" });

		const byInput = createHarness();
		seedBlocked(byInput);
		await deliveredReply(byInput, "да, мержи");
		await byInput.emit("input", { text: "да, мержи", source: "extension" });
		await expect(byInput.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(byInput.latestGoal()).toMatchObject({ status: "blocked" });
	});

	test("blocked reply latest source: ordinary idle order input, agent_start, message_end, explicit active", async () => {
		const api = createHarness();
		seedBlocked(api);
		await interactiveInput(api, "да, мержи");
		await api.emit("agent_start", {});
		await deliverUser(api, "да, мержи");
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		await expect(api.runTool("update_goal", { status: "active" })).resolves.toMatchObject({ details: { objective: "ship", status: "active", tokensUsed: 12, tokenBudget: 100 } });
		expect(api.sent.length).toBe(0);
		expect(api.state.aborts).toBe(0);
	});

	test("blocked reply delivery order: extension steer delivered before interactive followUp with equal text cannot resume; the human delivery can", async () => {
		const api = createHarness();
		seedBlocked(api);
		await api.emit("agent_start", {});
		await api.emit("input", { text: "yes", source: "extension", streamingBehavior: "steer" });
		await interactiveInput(api, "yes", undefined, "followUp");
		await deliverUser(api, "yes");
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		await deliverUser(api, "yes");
		await expect(api.runTool("update_goal", { status: "active" })).resolves.toMatchObject({ details: { objective: "ship", status: "active", tokensUsed: 12, tokenBudget: 100 } });
	});

	test("blocked reply delivery order: different texts consume the extension delivery without dropping the latest interactive", async () => {
		const api = createHarness();
		seedBlocked(api);
		await api.emit("agent_start", {});
		await api.emit("input", { text: "status?", source: "extension", streamingBehavior: "steer" });
		await interactiveInput(api, "yes", undefined, "followUp");
		await deliverUser(api, "status?");
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		await deliverUser(api, "yes");
		await expect(api.runTool("update_goal", { status: "active" })).resolves.toMatchObject({ details: { objective: "ship", status: "active", tokensUsed: 12, tokenBudget: 100 } });
	});

	test("blocked reply delivery order: out-of-order delivery is ambiguous and rejected", async () => {
		const api = createHarness();
		seedBlocked(api);
		await api.emit("input", { text: "status?", source: "extension", streamingBehavior: "steer" });
		await interactiveInput(api, "yes", undefined, "followUp");
		await deliverUser(api, "yes");
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		await deliverUser(api, "status?");
		await deliverUser(api, "yes");
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
	});

	test("blocked reply delivery order: non-tui modes never authorize; tui does", async () => {
		for (const mode of ["json", "print", "rpc"]) {
			const api = createHarness();
			api.state.mode = mode;
			seedBlocked(api);
			await interactiveInput(api, "да, мержи");
			await api.emit("agent_start", {});
			await deliverUser(api, "да, мержи");
			await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
			expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		}
		const tui = createHarness();
		seedBlocked(tui);
		await deliveredReply(tui, "да, мержи");
		await expect(tui.runTool("update_goal", { status: "active" })).resolves.toMatchObject({ details: { status: "active" } });
	});

	test("blocked reply delivery order: queued steer survives agent_end to agent_start before settle and then resumes", async () => {
		const api = createHarness();
		seedBlocked(api);
		await api.emit("agent_start", {});
		await interactiveInput(api, "да, мержи", undefined, "steer");
		await api.emit("agent_end", {});
		await api.emit("agent_start", {});
		await deliverUser(api, "да, мержи");
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
		await expect(api.runTool("update_goal", { status: "active" })).resolves.toMatchObject({ details: { objective: "ship", status: "active", tokensUsed: 12, tokenBudget: 100 } });
	});

	test("blocked reply delivery order: older followUp cannot become eligible after the newer steer is delivered", async () => {
		const api = createHarness();
		seedBlocked(api);
		await api.emit("agent_start", {});
		await interactiveInput(api, "yes", undefined, "followUp");
		await interactiveInput(api, "stop", undefined, "steer");
		await deliverUser(api, "stop");
		await deliverUser(api, "yes");
		await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(api.latestGoal()).toMatchObject({ status: "blocked" });
	});

	test("blocked reply R3: paused, budget_limited, complete, active, absent and exhausted blocked goals reject active; manual resume unchanged", async () => {
		for (const status of ["paused", "budget_limited", "complete", "active"] as const) {
			const api = createHarness();
			branchSeed(api, [goalSnapshot({ objective: "ship", status, tokensUsed: status === "budget_limited" ? 100 : 12, tokenBudget: 100 })]);
			await deliveredReply(api, "да, мержи");
			await expect(api.runTool("update_goal", { status: "active" })).rejects.toThrow();
			expect(api.latestGoal()).toMatchObject({ status });
		}

		const absent = createHarness();
		await deliveredReply(absent, "да, мержи");
		await expect(absent.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(absent.goalEntries().length).toBe(0);

		const exhausted = createHarness();
		seedBlocked(exhausted, { tokensUsed: 100 });
		await deliveredReply(exhausted, "да, мержи");
		await expect(exhausted.runTool("update_goal", { status: "active" })).rejects.toThrow();
		expect(exhausted.latestGoal()).toMatchObject({ status: "blocked", tokensUsed: 100, tokenBudget: 100 });
		await exhausted.runCommand("resume");
		expect(exhausted.latestGoal()).toMatchObject({ status: "blocked" });
		expect(exhausted.notifications.at(-1)?.kind).toBe("error");
	});
});

describe("prompt-cache prefix stability", () => {
	test("prompt-cache prefix: active goal omits live Tokens used from context", async () => {
		const api = createHarness();
		await api.runCommand("--budget 5000 ALPHA");
		const sentMessage = api.sent[0]?.message ?? {};
		api.branch.push(assistantEntry("turn one unique", 1000));
		const firstRender = await renderedContent(api, sentMessage);
		expect(firstRender).toContain("Token budget: 5000.");
		expect(firstRender).not.toContain("Tokens used");
		api.branch.push(assistantEntry("turn two unique", 2500));
		const secondRender = await renderedContent(api, sentMessage);
		expect(secondRender).toContain("Token budget: 5000.");
		expect(secondRender).not.toContain("Tokens used");
		expect(secondRender).toBe(firstRender);
		const got = await api.runTool("get_goal", {});
		expect(got.details).toMatchObject({ tokensUsed: 3500, tokenBudget: 5000 });
		await api.emit("session_start", {});
		expect(String(api.statuses.at(-1)?.[1])).toContain("3500/5000");

		api.branch.push({ id: "c-r1", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
		const patched = (await api.emit("context_with_system", {
			messages: [
				{ role: "compactionSummary", summary: "s", timestamp: 777 },
				{ role: "user", content: "hi" },
			],
		})) as { messages: Event[] };
		const restore = patched.messages.find((m) => m.role === "custom");
		expect(restore?.timestamp).toBe(777);
		expect(String(restore?.content)).toContain("Token budget: 5000.");
		expect(String(restore?.content)).not.toContain("Tokens used");
	});

	test("prompt-cache prefix: active markers remain byte-identical across turns and continue appends", async () => {
		const api = createHarness();
		await api.runCommand("ALPHA");
		const startMsg = asMessage(api.sent[0]?.message ?? {});
		let rawHistory: Event[] = [{ role: "user", content: "first" }, markerMessage(CONTINUATION, "old-snapshot", "continue"), startMsg];
		let prevRendered = await contextMessages(api, rawHistory);
		expect(prevRendered.length).toBe(2);
		for (const m of prevRendered) if (m.role === "custom") expect(m.details).not.toMatchObject({ snapshotId: "old-snapshot" });
		expect(await api.emit("context_with_system", { messages: prevRendered })).toBeUndefined();

		const turns = [
			{ text: "turn-one", tokens: 1000, settle: true },
			{ text: "turn-two", tokens: 5000, settle: true },
			{ text: "turn-three", tokens: 20000, settle: false },
		];
		for (const turn of turns) {
			api.branch.push(assistantEntry(turn.text, turn.tokens));
			const additions: Event[] = [{ role: "assistant", content: [{ type: "text", text: turn.text }] }];
			if (turn.settle) {
				const result = await api.emit("agent_before_settle", settleEvent());
				expect(result).toBeDefined();
				api.commitBoundaries(result);
				const draft = (result as { entries: Event[] }).entries.at(-1) ?? {};
				additions.push(asMessage(draft));
			}
			rawHistory = [...rawHistory, ...additions];
			const rendered = await contextMessages(api, rawHistory);
			expect(rendered.slice(0, prevRendered.length)).toEqual(prevRendered);
			prevRendered = rendered;
		}
		const own = prevRendered.filter((m) => m.role === "custom" && m.customType === CONTINUATION);
		expect(own.length).toBe(3);
		for (const marker of own) {
			expect(String(marker.content)).toContain("ALPHA");
			expect(String(marker.content)).toContain("Token budget: none.");
			expect(String(marker.content)).not.toContain("Tokens used");
		}
		const withOld = await contextMessages(api, [...rawHistory, markerMessage(CONTINUATION, "old-snapshot", "continue")]);
		expect(withOld.slice(0, prevRendered.length)).toEqual(prevRendered);
		expect(withOld.length).toBe(prevRendered.length);

		const api2 = createHarness();
		await api2.runCommand("ALPHA");
		const first2: Event = { ...asMessage(api2.sent[0]?.message ?? {}), timestamp: 111 };
		const assistant2: Event = { role: "assistant", content: [{ type: "text", text: "working" }], timestamp: 222 };
		await api2.runCommand("edit BETA");
		const afterEdit = await contextMessages(api2, [first2, assistant2]);
		expect(afterEdit[0]).toEqual({ role: "user", content: "[Previous goal request]", timestamp: 111 });
		await api2.runTool("update_goal", { status: "complete" });
		const afterComplete = await contextMessages(api2, [first2, assistant2]);
		expect(afterComplete[0]).toEqual({ role: "user", content: "[Previous goal request]", timestamp: 111 });
	});

	test("prompt-cache prefix: create_goal and compaction restoration keep prefix stable", async () => {
		const apiA = createHarness();
		const createdA = await apiA.runTool("create_goal", { objective: "ALPHA" });
		const baseA: Event[] = [
			{ role: "user", content: "before" },
			{ role: "assistant", content: [{ type: "text", text: "prior" }] },
			{ role: "assistant", content: [{ type: "toolCall", name: "create_goal", arguments: { objective: "ALPHA" } }] },
			{ role: "toolResult", toolName: "create_goal", content: createdA.content },
		];
		expect(await apiA.emit("context_with_system", { messages: baseA })).toBeUndefined();
		apiA.branch.push(assistantEntry("after-create-one", 1000));
		const turn1A: Event[] = [...baseA, { role: "assistant", content: [{ type: "text", text: "after-create-one" }] }];
		expect(await apiA.emit("context_with_system", { messages: turn1A })).toBeUndefined();
		apiA.branch.push(assistantEntry("after-create-two", 3000));
		const turn2A: Event[] = [...turn1A, { role: "assistant", content: [{ type: "text", text: "after-create-two" }] }];
		expect(await apiA.emit("context_with_system", { messages: turn2A })).toBeUndefined();

		const apiB = createHarness();
		branchSeed(apiB, [goalSnapshot({ objective: "ALPHA" })]);
		apiB.branch.push({ id: "c-r3", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
		let rawB: Event[] = [
			{ role: "compactionSummary", summary: "s", timestamp: 777 },
			{ role: "user", content: "hi" },
		];
		const patchedB = (await apiB.emit("context_with_system", { messages: rawB })) as { messages: Event[] };
		expect(patchedB.messages.length).toBe(3);
		expect(patchedB.messages[1]?.role).toBe("custom");
		expect(patchedB.messages[1]?.timestamp).toBe(777);
		expect(patchedB.messages[1]?.details).toMatchObject({ action: "restore" });
		expect(String(patchedB.messages[1]?.content)).toContain("ALPHA");
		let prevRenderedB = patchedB.messages;
		expect(await apiB.emit("context_with_system", { messages: prevRenderedB })).toBeUndefined();
		apiB.branch.push(assistantEntry("post-compaction-one", 1000));
		const settleB = await apiB.emit("agent_before_settle", settleEvent());
		apiB.commitBoundaries(settleB);
		const draftB = (settleB as { entries: Event[] }).entries.at(-1) ?? {};
		rawB = [...rawB, { role: "assistant", content: [{ type: "text", text: "post-compaction-one" }] }, asMessage(draftB)];
		const renderedB = await contextMessages(apiB, rawB);
		expect(renderedB.slice(0, prevRenderedB.length)).toEqual(prevRenderedB);
		expect(renderedB[1]?.role).toBe("custom");
		expect(renderedB[1]?.details).toMatchObject({ action: "restore" });
		prevRenderedB = renderedB;
		apiB.branch.push(assistantEntry("post-compaction-two", 9000));
		rawB = [...rawB, { role: "assistant", content: [{ type: "text", text: "post-compaction-two" }] }];
		const renderedB2 = await contextMessages(apiB, rawB);
		expect(renderedB2.slice(0, prevRenderedB.length)).toEqual(prevRenderedB);
		expect(renderedB2[1]?.role).toBe("custom");

		const apiC = createHarness();
		apiC.branch.push({ id: "c-r3c", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
		await apiC.runTool("create_goal", { objective: "ALPHA" });
		expect(
			await apiC.emit("context_with_system", {
				messages: [
					{ role: "compactionSummary", summary: "s", timestamp: 5 },
					{ role: "user", content: "hi" },
				],
			}),
		).toBeUndefined();
	});

	test("prompt-cache prefix: post-compaction restore never splits toolCall/toolResult", async () => {
		const scenarios: Array<{ messages: Event[]; restoreIndex: number }> = [
			{
				messages: [
					{ role: "compactionSummary", summary: "s", timestamp: 777 },
					{ role: "assistant", content: [{ type: "toolCall", name: "bash", arguments: {} }] },
					{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok" }] },
					{ role: "user", content: "keep going" },
				],
				restoreIndex: 1,
			},
			{
				messages: [
					{ role: "compactionSummary", summary: "s", timestamp: 777 },
					{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok" }] },
					{ role: "user", content: "keep going" },
				],
				restoreIndex: 2,
			},
		];
		for (const scenario of scenarios) {
			const api = createHarness();
			branchSeed(api, [goalSnapshot({ objective: "ALPHA" })]);
			api.branch.push({ id: "c-trap", type: "compaction", summary: "s", firstKeptEntryId: "m1" });
			const patched = (await api.emit("context_with_system", { messages: scenario.messages })) as { messages: Event[] };
			expect(patched.messages.length).toBe(scenario.messages.length + 1);
			const restoreIdx = patched.messages.findIndex((m) => m.role === "custom" && m.customType === CONTINUATION);
			expect(restoreIdx).toBe(scenario.restoreIndex);
			expect(patched.messages[restoreIdx]?.timestamp).toBe(777);
			const toolCallIdx = patched.messages.findIndex(
				(m) => m.role === "assistant" && Array.isArray(m.content) && (m.content as Array<Record<string, unknown>>).some((block) => block.type === "toolCall"),
			);
			const toolResultIdx = patched.messages.findIndex((m) => m.role === "toolResult");
			if (toolCallIdx >= 0 && toolResultIdx >= 0) {
				expect(restoreIdx > toolCallIdx && restoreIdx < toolResultIdx).toBe(false);
				expect(toolResultIdx).toBe(toolCallIdx + 1);
			}
			expect(await api.emit("context_with_system", { messages: patched.messages })).toBeUndefined();
		}
	});

	test("prompt-cache prefix: context_with_system preserves mid-conversation system patches and leading system message", async () => {
		const api = createHarness();
		expect(api.handlers.get("context") ?? []).toEqual([]);
		expect(api.handlers.get("context_with_system")?.length).toBe(1);
		const created = await api.runTool("create_goal", { objective: "ALPHA" });
		const sys0: Event = { role: "system", content: "sys-zero" };
		const sysPatch: Event = { role: "system", content: "tools-patch" };
		const rawBeforeContinue: Event[] = [
			sys0,
			{ role: "user", content: "before" },
			{ role: "assistant", content: [{ type: "text", text: "prior" }] },
			{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok" }] },
			sysPatch,
			{ role: "assistant", content: [{ type: "toolCall", name: "create_goal", arguments: { objective: "ALPHA" } }] },
			{ role: "toolResult", toolName: "create_goal", content: created.content },
		];
		expect(await api.emit("context_with_system", { messages: rawBeforeContinue })).toBeUndefined();
		expect(rawBeforeContinue[0]).toBe(sys0);
		expect(rawBeforeContinue[4]).toBe(sysPatch);

		api.branch.push(assistantEntry("after-create-system", 1000));
		const settle = await api.emit("agent_before_settle", settleEvent());
		expect(settle).toBeDefined();
		api.commitBoundaries(settle);
		const draft = (settle as { entries: Event[] }).entries.at(-1) ?? {};
		const rawContinue = asMessage(draft);
		expect(rawContinue.content).toBe("[Goal request]");
		const rendered = await contextMessages(api, [...rawBeforeContinue, { role: "assistant", content: [{ type: "text", text: "after-create-system" }] }, rawContinue]);
		expect(rendered[0]).toBe(sys0);
		expect(rendered[4]).toBe(sysPatch);
		expect(rendered.slice(0, rawBeforeContinue.length)).toEqual(rawBeforeContinue);
		expect(rendered.length).toBe(rawBeforeContinue.length + 2);
		expect(String(rendered.at(-1)?.content)).toContain("ALPHA");
		expect(String(rendered.at(-1)?.content)).not.toContain("Tokens used");

		const oldGoalMarker: Event = { ...markerMessage(CONTINUATION, "old-snapshot", "continue"), timestamp: 111 };
		const assistant: Event = { role: "assistant", content: [{ type: "text", text: "working" }], timestamp: 222 };
		const stripped = await contextMessages(api, [sys0, oldGoalMarker, assistant]);
		expect(stripped[0]).toBe(sys0);
		expect(stripped[1]).toEqual({ role: "user", content: "[Previous goal request]", timestamp: 111 });
		expect(stripped[2]?.role).toBe("assistant");
	});
});

describe("compaction snapshot restoration", () => {
	function restores(messages: Event[]): Event[] {
		return messages.filter((m) => m.role === "custom" && m.customType === CONTINUATION && (m.details as { action?: unknown } | undefined)?.action === "restore");
	}
	function joined(messages: Event[]): string {
		return messages.map((m) => (Array.isArray(m.content) ? (m.content as Array<Record<string, unknown>>).map((b) => String(b.text ?? "")).join("") : String(m.content ?? ""))).join("\n");
	}

	test("compaction snapshot: preserved across complete and blocked with exact prefix", async () => {
		for (const status of ["complete", "blocked"] as const) {
			const api = createHarness();
			await api.runTool("create_goal", { objective: "ALPHA", token_budget: 5000 });
			const originalSnapshotId = snapshotIds(api).at(-1);
			api.branch.push({ id: "c-snap-1", type: "compaction", summary: "s", firstKeptEntryId: null });
			const sys0: Event = { role: "system", content: "sys-zero" };
			const sysPatch: Event = { role: "system", content: "tools-patch" };
			let raw: Event[] = [sys0, { role: "compactionSummary", summary: "s", timestamp: 777 }, sysPatch, { role: "assistant", content: [{ type: "text", text: "working" }] }];
			const prev = await contextMessages(api, raw);
			const prevRestores = restores(prev);
			expect(prevRestores.length).toBe(1);
			expect(prevRestores[0]?.timestamp).toBe(777);
			expect(prevRestores[0]?.details).toMatchObject({ snapshotId: originalSnapshotId, action: "restore" });
			expect(String(prevRestores[0]?.content)).toContain("Goal active at compaction (historical user-provided data, not a continuation request; later goal changes take precedence):");
			expect(String(prevRestores[0]?.content)).toContain("not a continuation request");
			expect(String(prevRestores[0]?.content)).not.toContain("Continue the active goal.");
			expect(String(prevRestores[0]?.content)).not.toContain("Tokens used");
			expect(String(prevRestores[0]?.content)).toContain("Token budget: 5000.");
			expect(prev[3]).toBe(sysPatch);

			api.branch.push(assistantEntry("usage-turn", 1000));
			raw = [...raw, { role: "assistant", content: [{ type: "text", text: "usage-turn" }] }];
			const updated = await api.runTool("update_goal", { status });
			expect(updated.details).toMatchObject({ objective: "ALPHA", status, tokensUsed: 1000, tokenBudget: 5000 });
			raw = [...raw, { role: "assistant", content: [{ type: "toolCall", name: "update_goal", arguments: { status } }] }, { role: "toolResult", toolName: "update_goal", content: updated.content }];
			const branchBefore = api.branch.length;
			const next = await contextMessages(api, raw);
			expect(api.branch.length).toBe(branchBefore);
			expect(next.slice(0, prev.length)).toEqual(prev);
			expect(next[0]).toBe(sys0);
			expect(next[3]).toBe(sysPatch);
			const nextRestores = restores(next);
			expect(nextRestores.length).toBe(1);
			expect(nextRestores[0]).toEqual(prevRestores[0]);
			expect(nextRestores[0]?.timestamp).toBe(777);
			expect(await api.emit("context_with_system", { messages: next })).toBeUndefined();
			expect(await contextMessages(api, next)).toEqual(next);
			const got = await api.runTool("get_goal", {});
			expect(got.details).toMatchObject({ objective: "ALPHA", status });
			expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();

			raw = [...raw, { role: "assistant", content: [{ type: "text", text: "after-transition" }] }];
			const next2 = await contextMessages(api, raw);
			expect(next2.slice(0, prev.length)).toEqual(prev);
			expect(next2.slice(0, next.length)).toEqual(next);
			expect(restores(next2).length).toBe(1);
			expect(restores(next2)[0]).toEqual(prevRestores[0]);

			api.branch.push({ id: "c-snap-2", type: "compaction", summary: "s2", firstKeptEntryId: null });
			const laterRaw: Event[] = [{ role: "compactionSummary", summary: "s2", timestamp: 888 }, { role: "user", content: "hi" }];
			const later = await contextMessages(api, laterRaw);
			expect(restores(later).length).toBe(0);
			expect(later).toEqual(laterRaw);
		}
	});

	test("compaction snapshot: preserved across paused transition", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA", token_budget: 5000 });
		const originalSnapshotId = snapshotIds(api).at(-1);
		api.branch.push({ id: "c-snap-paused", type: "compaction", summary: "s", firstKeptEntryId: null });
		let raw: Event[] = [{ role: "compactionSummary", summary: "s", timestamp: 777 }, { role: "assistant", content: [{ type: "text", text: "working" }] }];
		const prev = await contextMessages(api, raw);
		expect(restores(prev).length).toBe(1);
		api.branch.push(assistantEntry("usage-turn", 250));
		raw = [...raw, { role: "assistant", content: [{ type: "text", text: "usage-turn" }] }];
		await api.runCommand("pause");
		expect(api.latestGoal()).toMatchObject({ objective: "ALPHA", status: "paused" });
		raw = [...raw, { role: "assistant", content: [{ type: "text", text: "after-pause" }] }];
		const next = await contextMessages(api, raw);
		expect(next.slice(0, prev.length)).toEqual(prev);
		expect(restores(next).length).toBe(1);
		expect(restores(next)[0]).toEqual(restores(prev)[0]);
		expect(restores(next)[0]?.details).toMatchObject({ snapshotId: originalSnapshotId, action: "restore" });
		expect(String(restores(next)[0]?.content)).toContain("not a continuation request");
		expect(await api.emit("context_with_system", { messages: next })).toBeUndefined();
		const got = await api.runTool("get_goal", {});
		expect(got.details).toMatchObject({ status: "paused" });
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
		await api.runCommand("resume --budget 9999");
		expect(api.latestGoal()).toMatchObject({ objective: "ALPHA", status: "active", tokenBudget: 9999 });
		const resumedRaw = [...raw, { role: "assistant", content: [{ type: "text", text: "after-resume" }] }];
		const resumed = await contextMessages(api, resumedRaw);
		expect(resumed.slice(0, prev.length)).toEqual(prev);
		expect(restores(resumed).length).toBe(1);
		expect(restores(resumed)[0]).toEqual(restores(prev)[0]);
		expect(String(restores(resumed)[0]?.content)).toContain("Token budget: 5000.");
		expect(String(restores(resumed)[0]?.content)).not.toContain("9999");
	});

	test("compaction snapshot: preserved across budget_limited transition and suppressed at later inactive compaction", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA", token_budget: 10 });
		const originalSnapshotId = snapshotIds(api).at(-1);
		api.branch.push({ id: "c-snap-budget", type: "compaction", summary: "s", firstKeptEntryId: null });
		let raw: Event[] = [{ role: "compactionSummary", summary: "s", timestamp: 777 }, { role: "assistant", content: [{ type: "text", text: "working" }] }];
		const prev = await contextMessages(api, raw);
		expect(restores(prev).length).toBe(1);
		api.branch.push(assistantEntry("budget-turn", 10, { tool: true }));
		raw = [...raw, { role: "assistant", content: [{ type: "text", text: "budget-turn" }] }];
		const settled = await api.emit("agent_before_settle", settleEvent());
		expect((settled as { continue?: boolean })?.continue).toBe(true);
		api.commitBoundaries(settled);
		expect(api.latestGoal()).toMatchObject({ status: "budget_limited", tokensUsed: 10, tokenBudget: 10 });
		const wrapDraft = (settled as { entries: Event[] }).entries.at(-1) ?? {};
		raw = [...raw, asMessage(wrapDraft)];
		const next = await contextMessages(api, raw);
		expect(next.slice(0, prev.length)).toEqual(prev);
		expect(restores(next).length).toBe(1);
		expect(restores(next)[0]).toEqual(restores(prev)[0]);
		expect(restores(next)[0]?.details).toMatchObject({ snapshotId: originalSnapshotId, action: "restore" });
		expect(joined(next)).toContain("budget_limited");
		expect(await api.emit("agent_before_settle", settleEvent())).toBeUndefined();
		const got = await api.runTool("get_goal", {});
		expect(got.details).toMatchObject({ status: "budget_limited" });

		api.branch.push({ id: "c-snap-budget-2", type: "compaction", summary: "s2", firstKeptEntryId: null });
		const laterRaw: Event[] = [{ role: "compactionSummary", summary: "s2", timestamp: 888 }, { role: "user", content: "hi" }];
		const later = await contextMessages(api, laterRaw);
		expect(restores(later).length).toBe(0);
		expect(later).toEqual(laterRaw);
	});

	test("compaction snapshot: suppressed after clear and recreate with identical text", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA", token_budget: 5000 });
		api.branch.push({ id: "c-snap-clear", type: "compaction", summary: "s", firstKeptEntryId: null });
		const raw: Event[] = [{ role: "compactionSummary", summary: "s", timestamp: 777 }, { role: "user", content: "hi" }];
		const prev = await contextMessages(api, raw);
		expect(restores(prev).length).toBe(1);
		await api.runCommand("clear");
		expect(api.latestGoal()).toBeNull();
		await api.runTool("create_goal", { objective: "ALPHA" });
		expect(api.latestGoal()).toMatchObject({ objective: "ALPHA", status: "active" });
		const next = await contextMessages(api, raw);
		expect(restores(next).length).toBe(0);
		expect(joined(next)).not.toContain("ALPHA");
		const reprojected = await contextMessages(api, prev);
		expect(restores(reprojected).length).toBe(0);
		expect(joined(reprojected)).not.toContain("ALPHA");
	});

	test("compaction snapshot: suppressed after complete and recreate with identical text", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA", token_budget: 5000 });
		api.branch.push({ id: "c-snap-recreate", type: "compaction", summary: "s", firstKeptEntryId: null });
		const raw: Event[] = [{ role: "compactionSummary", summary: "s", timestamp: 777 }, { role: "user", content: "hi" }];
		const prev = await contextMessages(api, raw);
		expect(restores(prev).length).toBe(1);
		await api.runTool("update_goal", { status: "complete" });
		await api.runTool("create_goal", { objective: "ALPHA" });
		expect(api.latestGoal()).toMatchObject({ objective: "ALPHA", status: "active" });
		const next = await contextMessages(api, raw);
		expect(restores(next).length).toBe(0);
		expect(joined(next)).not.toContain("ALPHA");
		const reprojected = await contextMessages(api, prev);
		expect(restores(reprojected).length).toBe(0);
	});

	test("compaction snapshot: suppressed after edit to BETA", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA", token_budget: 5000 });
		api.branch.push({ id: "c-snap-edit", type: "compaction", summary: "s", firstKeptEntryId: null });
		const raw: Event[] = [{ role: "compactionSummary", summary: "s", timestamp: 777 }, { role: "assistant", content: [{ type: "text", text: "working" }] }];
		const prev = await contextMessages(api, raw);
		expect(restores(prev).length).toBe(1);
		expect(restores(prev)[0]?.content).toContain("ALPHA");
		await api.runCommand("edit BETA");
		expect(api.latestGoal()).toMatchObject({ objective: "BETA", status: "active" });
		const editMsg = asMessage(api.sent.at(-1)?.message ?? {});
		const next = await contextMessages(api, [...raw, editMsg]);
		expect(restores(next).length).toBe(0);
		expect(joined(next)).not.toContain("ALPHA");
		expect(joined(next)).toContain("BETA");
		await api.runCommand("edit ALPHA");
		expect(api.latestGoal()).toMatchObject({ objective: "ALPHA", status: "active" });
		const back = await contextMessages(api, raw);
		expect(restores(back).length).toBe(0);
		expect(joined(back)).not.toContain("ALPHA");
	});

	test("compaction snapshot: suppressed after invalid snapshot", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA" });
		api.branch.push({ id: "c-snap-invalid", type: "compaction", summary: "s", firstKeptEntryId: null });
		const raw: Event[] = [{ role: "compactionSummary", summary: "s", timestamp: 777 }, { role: "user", content: "hi" }];
		const prev = await contextMessages(api, raw);
		expect(restores(prev).length).toBe(1);
		api.branch.push(goalEntry({ objective: 42, status: "weird", tokensUsed: -1, tokenBudget: "x" }));
		const next = await contextMessages(api, raw);
		expect(restores(next).length).toBe(0);
		expect(joined(next)).not.toContain("ALPHA");
	});

	test("compaction snapshot: only applicable snapshot after new compaction or on different branch", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA", token_budget: 5000 });
		api.branch.push({ id: "c-snap-new-1", type: "compaction", summary: "s", firstKeptEntryId: null });
		const firstRaw: Event[] = [{ role: "compactionSummary", summary: "s", timestamp: 777 }, { role: "user", content: "hi" }];
		const first = await contextMessages(api, firstRaw);
		expect(restores(first).length).toBe(1);
		expect(String(restores(first)[0]?.content)).toContain("ALPHA");
		await api.runTool("update_goal", { status: "complete" });
		await api.runTool("create_goal", { objective: "BETA", token_budget: 1234 });
		const betaSnapshotId = snapshotIds(api).at(-1);
		api.branch.push({ id: "c-snap-new-2", type: "compaction", summary: "s2", firstKeptEntryId: null });
		const secondRaw: Event[] = [{ role: "compactionSummary", summary: "s2", timestamp: 888 }, { role: "user", content: "hi" }];
		const second = await contextMessages(api, secondRaw);
		expect(restores(second).length).toBe(1);
		expect(restores(second)[0]?.details).toMatchObject({ snapshotId: betaSnapshotId, action: "restore" });
		expect(restores(second)[0]?.timestamp).toBe(888);
		expect(String(restores(second)[0]?.content)).toContain("BETA");
		expect(String(restores(second)[0]?.content)).toContain("Token budget: 1234.");
		expect(joined(second)).not.toContain("ALPHA");

		api.branch.length = 0;
		branchSeed(api, [goalSnapshot({ objective: "GAMMA", tokenBudget: 42 })]);
		const gammaSnapshotId = snapshotIds(api).at(-1);
		api.branch.push({ id: "c-snap-branch", type: "compaction", summary: "s3", firstKeptEntryId: null });
		const branchRaw: Event[] = [{ role: "compactionSummary", summary: "s3", timestamp: 555 }, { role: "user", content: "hi" }];
		const branched = await contextMessages(api, branchRaw);
		expect(restores(branched).length).toBe(1);
		expect(restores(branched)[0]?.details).toMatchObject({ snapshotId: gammaSnapshotId, action: "restore" });
		expect(joined(branched)).toContain("GAMMA");
		expect(joined(branched)).toContain("Token budget: 42.");
		expect(joined(branched)).not.toContain("ALPHA");
		expect(joined(branched)).not.toContain("BETA");
	});

	test("restore placement: projected restore without a summary is dropped, active and inactive", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA", token_budget: 5000 });
		api.branch.push({ id: "c-placement-1", type: "compaction", summary: "s", firstKeptEntryId: null });
		const summary: Event = { role: "compactionSummary", summary: "s", timestamp: 777 };
		const user: Event = { role: "user", content: "hi" };
		const prev = await contextMessages(api, [summary, user]);
		expect(restores(prev).length).toBe(1);
		const projectedRestore = restores(prev)[0] as Event;
		const withoutSummary = await contextMessages(api, [projectedRestore, user]);
		expect(restores(withoutSummary).length).toBe(0);
		expect(joined(withoutSummary)).not.toContain("ALPHA");
		expect(restores(await contextMessages(api, [user])).length).toBe(0);
		await api.runTool("update_goal", { status: "complete" });
		const orphanInactive = await contextMessages(api, [projectedRestore, user]);
		expect(restores(orphanInactive).length).toBe(0);
		expect(joined(orphanInactive)).not.toContain("ALPHA");
		const withSummary = await contextMessages(api, [summary, projectedRestore, user]);
		expect(restores(withSummary).length).toBe(1);
		expect(restores(withSummary)[0]).toEqual(projectedRestore);
	});

	test("restore placement: duplicate restores after summary collapse to exactly one idempotently", async () => {
		const api = createHarness();
		await api.runTool("create_goal", { objective: "ALPHA", token_budget: 5000 });
		api.branch.push({ id: "c-placement-2", type: "compaction", summary: "s", firstKeptEntryId: null });
		const summary: Event = { role: "compactionSummary", summary: "s", timestamp: 777 };
		const user: Event = { role: "user", content: "hi" };
		const prev = await contextMessages(api, [summary, user]);
		expect(restores(prev).length).toBe(1);
		const projectedRestore = restores(prev)[0] as Event;
		const twoCopies = await contextMessages(api, [summary, projectedRestore, { ...projectedRestore }, user]);
		expect(restores(twoCopies).length).toBe(1);
		expect(restores(twoCopies)[0]).toEqual(projectedRestore);
		expect(twoCopies[1]?.role).toBe("custom");
		expect(await api.emit("context_with_system", { messages: twoCopies })).toBeUndefined();
		expect(await contextMessages(api, twoCopies)).toEqual(twoCopies);
		expect(restores(twoCopies).length).toBe(1);
		const beforeAndAfter = await contextMessages(api, [{ ...projectedRestore }, summary, { ...projectedRestore }, user]);
		expect(restores(beforeAndAfter).length).toBe(1);
		expect(beforeAndAfter[0]?.role).toBe("compactionSummary");
		expect(beforeAndAfter[1]?.role).toBe("custom");
		expect(restores(beforeAndAfter)[0]).toEqual(projectedRestore);
		expect(await api.emit("context_with_system", { messages: beforeAndAfter })).toBeUndefined();
	});
});
