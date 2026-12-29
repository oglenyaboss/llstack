import { describe, expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createContextPruneExtension } from "../experimental/context-prune";

type Event = Record<string, unknown>;
type Ctx = Record<string, unknown>;
type Handler = (event: Event, ctx: Ctx) => unknown;

function createApi() {
	const handlers = new Map<string, Handler[]>();
	const tools = new Map<string, Record<string, unknown>>();
	const sent: Array<{ message: Event; options: Event }> = [];
	let settings: Record<string, unknown> | undefined;
	const api = {
		handlers,
		tools,
		sent,
		sendMessage(message: Event, options: Event) {
			sent.push({ message, options });
		},
		on(name: string, handler: Handler) {
			handlers.set(name, [...(handlers.get(name) ?? []), handler]);
		},
		registerTool(tool: Record<string, unknown>) {
			tools.set(String(tool.name), tool);
		},
		getSettings() {
			return settings;
		},
		setSettings(next: Record<string, unknown> | undefined) {
			settings = next;
		},
		emit(name: string, event: Event, ctx: Ctx) {
			let result: unknown;
			for (const handler of handlers.get(name) ?? []) {
				const next = handler(event, ctx);
				if (next !== undefined) result = next;
			}
			return result;
		},
		emitTurnEnd(event: Event, ctx: Ctx) {
			let result: unknown;
			for (const handler of handlers.get("turn_end") ?? []) {
				const next = handler(event, ctx) as { entries?: Event[] } | undefined;
				if (next?.entries) {
					event = { ...event, entries: next.entries };
					commitDrafts(ctx, next.entries);
				}
				if (next !== undefined) result = next;
			}
			return result;
		},
	};
	return api;
}

function projection(content: string, extra?: string) {
	return [
		{
			sourceEntry: { id: "projected-1", type: "message" },
			messages: [{ role: "assistant", content }, ...(extra ? [{ role: "assistant", content: extra }] : [])],
		},
	];
}

function commitDrafts(ctx: Ctx, entries: Event[]): void {
	const manager = ctx.sessionManager as { getBranch?: () => Event[] };
	const branch = manager.getBranch?.();
	if (!Array.isArray(branch)) return;
	let index = 0;
	for (const entry of entries) {
		if (entry.type !== "compaction" && entry.type !== "custom_message") continue;
		branch.push({ ...entry, id: String(entry.id ?? `committed-${++index}`) });
	}
}

function makeCtx(options: {
	tokens: number | null;
	contextWindow?: number | null;
	modelId?: string;
	modelProvider?: string;
	projection?: unknown[];
	branch?: unknown[];
	entries?: unknown[];
	sessionId?: string;
} = { tokens: 120_000 }) {
	const branch = options.branch ?? options.entries ?? [];
	return {
		model: options.modelId ? { id: options.modelId, provider: options.modelProvider ?? "openai-codex" } : undefined,
		getContextUsage: () => ({ tokens: options.tokens, contextWindow: options.contextWindow ?? 500_000 }),
		sessionManager: {
			getBranch: () => branch,
			getEntries: () => options.entries ?? branch,
			buildSessionProjection: () => ({ entries: options.projection ?? [] }),
			getSessionId: () => options.sessionId ?? "s1",
			getCwd: () => "/repo",
			getSessionFile: () => "/repo/s1.jsonl",
			getLeafId: () => "leaf-1",
		},
	};
}

function install(logDir: string) {
	const api = createApi();
	createContextPruneExtension({ logDir })(api as never);
	return api;
}

async function callTool(api: ReturnType<typeof createApi>, name: string, params: Event, ctx: Ctx) {
	const tool = api.tools.get(name);
	if (!tool) throw new Error(`missing tool ${name}`);
	return (await (tool.execute as (...args: unknown[]) => Promise<Record<string, unknown>>)(
		"call-1",
		params,
		new AbortController().signal,
		() => {},
		ctx,
	)) as { isError?: boolean; details?: Record<string, unknown>; content?: unknown };
}

const BIG_HANDOFF = "x".repeat(180_000);
const LARGE_PROJECTION = projection("p".repeat(480_000));
const HANDOFF = "## Goal\nFinish PR2";

function checkpointTurn(
	options: {
		handoff?: string;
		text?: string;
		thinking?: string;
		entries?: Event[];
		messageEntryId?: string;
		secondTool?: { name: string; arguments: Event; resultText: string };
	} = {},
) {
	const content: Event[] = [];
	if (options.thinking) content.push({ type: "thinking", thinking: options.thinking });
	if (options.text !== undefined) content.push({ type: "text", text: options.text });
	content.push({ type: "toolCall", id: "call-1", name: "context_checkpoint", arguments: { handoff: options.handoff ?? HANDOFF } });
	const toolResults: Event[] = [
		{ role: "toolResult", toolCallId: "call-1", toolName: "context_checkpoint", content: [{ type: "text", text: "queued" }] },
	];
	if (options.secondTool) {
		content.push({ type: "toolCall", id: "call-2", name: options.secondTool.name, arguments: options.secondTool.arguments });
		toolResults.push({
			role: "toolResult",
			toolCallId: "call-2",
			toolName: options.secondTool.name,
			content: [{ type: "text", text: options.secondTool.resultText }],
		});
	}
	return {
		outcome: "completed",
		messageEntryId: options.messageEntryId ?? "msg-42",
		entries: options.entries ?? [],
		message: { role: "assistant", content },
		toolResults,
	};
}

function logs(logDir: string): Array<Record<string, unknown>> {
	const result: Array<Record<string, unknown>> = [];
	for (const file of readdirSync(logDir)) {
		if (!file.endsWith(".jsonl")) continue;
		for (const line of readFileSync(join(logDir, file), "utf8").trim().split("\n")) {
			if (line) result.push(JSON.parse(line) as Record<string, unknown>);
		}
	}
	return result;
}

function lastText(patch: unknown): string {
	const content = (patch as { content: Array<{ text?: string }> }).content;
	return content[content.length - 1]?.text ?? "";
}

function assistantTurn(cost: number, stopReason?: string) {
	return {
		type: "message",
		message: {
			role: "assistant",
			stopReason,
			usage: { input: 400, cacheRead: 0, cacheWrite: 0, output: 100, cost },
		},
	};
}

describe("context-prune", () => {
	test("R4 registers only context_checkpoint with a plain handoff schema", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-schema-")));
		expect([...api.tools.keys()]).toEqual(["context_checkpoint"]);
		const parameters = api.tools.get("context_checkpoint")?.parameters as Record<string, unknown>;
		expect(parameters.type).toBe("object");
		expect(parameters.required).toEqual(["handoff"]);
		expect((parameters.properties as Record<string, Record<string, unknown>>).handoff?.type).toBe("string");
		const tool = api.tools.get("context_checkpoint") ?? {};
		const guidelines = tool.promptGuidelines as string[];
		expect(String(tool.description)).toContain("Replace everything before the current turn");
		expect(String(tool.description)).toContain("native compaction entry at turn end");
		expect(String(tool.description)).toContain("Raw history stays on disk");
		expect(guidelines.join("\n")).toContain("every open or parallel lane on one line");
		expect(guidelines.join("\n")).toContain("Defer");
	});

	test("R5 rejects empty handoff", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-empty-")));
		const result = await callTool(api, "context_checkpoint", { handoff: "   " }, makeCtx());
		expect(result.isError).toBe(true);
		expect(result.details?.reason).toBe("empty_handoff");
	});

	test("R5 rejects low-ROI checkpoint at 45k context", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-low-")));
		const result = await callTool(api, "context_checkpoint", { handoff: "h".repeat(4_000) }, makeCtx({ tokens: 45_000 }));
		expect(result.isError).toBe(true);
		expect(result.details?.reason).toBe("low_roi_checkpoint");
		expect(result.details?.estSavedTokens as number).toBeLessThan(40_000);
	});

	test("R5 rejects a huge handoff when retained exceeds 85 percent of saved", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-ratio-")));
		const result = await callTool(api, "context_checkpoint", { handoff: BIG_HANDOFF }, makeCtx({ tokens: 110_000, projection: LARGE_PROJECTION }));
		expect(result.isError).toBe(true);
		expect(result.details?.reason).toBe("low_roi_checkpoint");
		expect(result.details?.estRetainedTokens).toBe(59_000);
		expect(result.details?.estSavedTokens).toBe(51_000);
	});

	test("R5 rejects a second checkpoint in the same turn", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-dup-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		expect((await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx)).isError).toBeFalsy();
		const second = await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(second.isError).toBe(true);
		expect(second.details?.reason).toBe("already_queued");
	});

	test("R6 queues a profitable checkpoint and emits a native compaction draft at turn_end", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-apply-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		const queued = await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(queued.isError).toBeFalsy();
		expect(queued.details?.ok).toBe(true);
		const result = api.emit(
			"turn_end",
			{ outcome: "completed", messageEntryId: "msg-42", entries: [] },
			ctx,
		) as { entries: Record<string, unknown>[] };
		const details = (result.entries[0]?.details ?? {}) as Record<string, unknown>;
		expect(typeof details.checkpointId).toBe("string");
		expect(result.entries).toEqual([
			{
				type: "compaction",
				summary: HANDOFF,
				firstKeptEntryId: "msg-42",
				details: {
					source: "context-prune",
					checkpointId: details.checkpointId,
					estSavedTokens: 105_995,
					estRetainedTokens: 14_005,
					ctxBefore: 120_000,
				},
			},
		]);
		expect(result.entries.some((entry) => entry.type === "context_edit")).toBe(false);
	});

	test("R1 standalone checkpoint emits retain-none summary preserving visible text without thinking", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r1-standalone-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		const queued = await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(queued.isError).toBeFalsy();
		expect(queued.details?.estRetainedTokens).toBe(14_005);
		expect(queued.details?.estSavedTokens).toBe(105_995);
		const result = api.emitTurnEnd(checkpointTurn({ thinking: "hidden reasoning", text: "Progress" }), ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[0]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries).toEqual([
			{
				type: "compaction",
				summary: `${HANDOFF}\n\nProgress`,
				firstKeptEntryId: null,
				details: {
					source: "context-prune",
					checkpointId: details.checkpointId,
					estSavedTokens: 107_993,
					estRetainedTokens: 12_007,
					ctxBefore: 120_000,
				},
			},
		]);
		expect(JSON.stringify(result.entries)).not.toContain("hidden reasoning");
	});

	test("R1 standalone checkpoint without visible text keeps the handoff only", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r1-standalone-notext-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const result = api.emitTurnEnd(checkpointTurn({ thinking: "hidden reasoning" }), ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[0]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]?.firstKeptEntryId).toBeNull();
		expect(result.entries[0]?.summary).toBe(HANDOFF);
		expect(details.estRetainedTokens).toBe(12_005);
		expect(details.estSavedTokens).toBe(107_995);
	});

	test("R1 standalone checkpoint does not repeat visible text already in the handoff", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r1-standalone-included-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		const handoff = "Progress reported. ## Goal\nFinish PR2";
		await callTool(api, "context_checkpoint", { handoff }, ctx);
		const result = api.emitTurnEnd(checkpointTurn({ handoff, text: "Progress" }), ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[0]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]?.firstKeptEntryId).toBeNull();
		expect(result.entries[0]?.summary).toBe(handoff);
		expect(details.estRetainedTokens).toBe(12_010);
		expect(details.estSavedTokens).toBe(107_990);
	});

	test("R1 standalone checkpoint with oversized visible text is skipped at turn_end", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-r1-standalone-oversized-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const draft = api.emitTurnEnd(checkpointTurn({ text: "v".repeat(200_000) }), ctx);
		expect(draft).toBeUndefined();
		const skipped = logs(logDir).find((record) => record.event === "checkpoint_skipped");
		expect(skipped?.reason).toBe("low_roi_at_turn_end");
		expect(skipped?.actualRetainedTokens).toBe(62_005);
		expect(skipped?.actualSavedTokens).toBe(57_995);
	});

	test("R2 checkpoint beside a second tool keeps the anchored boundary and real kept-turn ROI", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r2-mixed-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const result = api.emitTurnEnd(
			checkpointTurn({ text: "Progress", secondTool: { name: "bash", arguments: { command: "ls" }, resultText: "ok" } }),
			ctx,
		) as { entries: Record<string, unknown>[] };
		const details = (result.entries[0]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]?.firstKeptEntryId).toBe("msg-42");
		expect(result.entries[0]?.summary).toBe(HANDOFF);
		expect(details.estRetainedTokens).toBe(12_028);
		expect(details.estSavedTokens).toBe(107_972);
	});

	test("R2 prior custom_message draft keeps the anchored boundary for a sole checkpoint", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r2-prior-custom-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const prior = { type: "custom_message", customType: "other", content: "keep me", display: false };
		const result = api.emitTurnEnd(checkpointTurn({ text: "Progress", entries: [prior] }), ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[1]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]).toEqual(prior);
		expect(result.entries[1]?.firstKeptEntryId).toBe("msg-42");
		expect(result.entries[1]?.summary).toBe(HANDOFF);
		expect(details.estRetainedTokens).toBe(12_024);
		expect(details.estSavedTokens).toBe(107_976);
	});

	test("review regression R1: context_edit on current assistant keeps anchored handoff without original text", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-review-r1-message-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const edit = { type: "context_edit", targetId: "msg-42", replacement: { content: [{ type: "text", text: "REPLACEMENT" }, { type: "toolCall", id: "call-1", name: "context_checkpoint", arguments: { handoff: HANDOFF } }] } };
		const event = { ...checkpointTurn({ text: "ORIGINAL", entries: [edit] }), toolResultEntryIds: ["result-1"] };
		const result = api.emitTurnEnd(event, ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[1]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]).toEqual(edit);
		expect(result.entries[1]?.firstKeptEntryId).toBe("msg-42");
		expect(result.entries[1]?.summary).toBe(HANDOFF);
		expect(details.estRetainedTokens).toBe(12_022);
		expect(details.estSavedTokens).toBe(107_978);
		expect(JSON.stringify(result.entries[1])).not.toContain("ORIGINAL");
	});

	test("review regression R1: context_edit on tool result keeps anchored handoff without original text", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-review-r1-result-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const edit = { type: "context_edit", targetId: "result-1", replacement: { content: "EDITED RESULT" } };
		const event = { ...checkpointTurn({ text: "ORIGINAL", entries: [edit] }), toolResultEntryIds: ["result-1"] };
		const result = api.emitTurnEnd(event, ctx) as { entries: Record<string, unknown>[] };
		expect(result.entries[0]).toEqual(edit);
		expect(result.entries[1]?.firstKeptEntryId).toBe("msg-42");
		expect(result.entries[1]?.summary).toBe(HANDOFF);
		expect(JSON.stringify(result.entries[1])).not.toContain("ORIGINAL");
	});

	test("review regression R1: unrelated context_edit still allows retain-none checkpoint", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-review-r1-unrelated-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const edit = { type: "context_edit", targetId: "earlier-entry", replacement: { content: "REPLACEMENT" } };
		const event = { ...checkpointTurn({ text: "Progress", entries: [edit] }), toolResultEntryIds: ["result-1"] };
		const result = api.emitTurnEnd(event, ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[1]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]).toEqual(edit);
		expect(result.entries[1]?.firstKeptEntryId).toBeNull();
		expect(result.entries[1]?.summary).toBe(`${HANDOFF}\n\nProgress`);
		expect(details.estRetainedTokens).toBe(12_007);
		expect(details.estSavedTokens).toBe(107_993);
	});

	test("review regression R2: projected prior custom_message can reject checkpoint at turn_end", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-review-r2-preview-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const prior = { type: "custom_message", customType: "other", content: "keep me", display: false };
		const event = {
			...checkpointTurn({ text: "Progress", entries: [prior] }),
			toolResultEntryIds: ["result-1"],
			context: {
				contextEntries: [
					{ sourceEntry: { id: "pre-anchor", type: "message" }, messages: [{ role: "user", content: "p".repeat(480_000) }] },
					{
						sourceEntry: { id: "msg-42", type: "message" },
						messages: [{ role: "assistant", content: [{ type: "text", text: "Progress" }, { type: "toolCall", id: "call-1", name: "context_checkpoint", arguments: { handoff: HANDOFF } }] }],
					},
					{ sourceEntry: { id: "result-1", type: "message" }, messages: [{ role: "toolResult", toolCallId: "call-1", toolName: "context_checkpoint", content: [{ type: "text", text: "queued" }] }] },
					{ sourceEntry: { id: "custom-1", type: "custom_message" }, messages: [{ role: "custom", customType: "other", content: "q".repeat(240_000), display: false }] },
				],
			},
		};
		const draft = api.emitTurnEnd(event, ctx);
		expect(draft).toBeUndefined();
		const skipped = logs(logDir).find((record) => record.event === "checkpoint_skipped");
		expect(skipped?.reason).toBe("low_roi_at_turn_end");
		expect(skipped?.keptTurnTokens).toBe(60_017);
		expect(skipped?.actualRetainedTokens).toBe(72_022);
		expect(skipped?.actualSavedTokens).toBe(47_978);
	});

	test("review regression R2: projected tail counts edited payload once and ignores pre-anchor messages", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-review-r2-tail-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const replacementContent = [
			{ type: "text", text: "REPLACEMENT" },
			{ type: "toolCall", id: "call-1", name: "context_checkpoint", arguments: { handoff: HANDOFF } },
		];
		const edit = { type: "context_edit", targetId: "msg-42", replacement: { content: replacementContent } };
		const event = {
			...checkpointTurn({ text: "ORIGINAL", entries: [edit] }),
			toolResultEntryIds: ["result-1"],
			context: {
				contextEntries: [
					{ sourceEntry: { id: "pre-anchor", type: "message" }, messages: [{ role: "user", content: "p".repeat(480_000) }] },
					{ sourceEntry: { id: "msg-42", type: "message" }, messages: [{ role: "assistant", content: replacementContent }] },
					{ sourceEntry: { id: "result-1", type: "message" }, messages: [{ role: "toolResult", toolCallId: "call-1", toolName: "context_checkpoint", content: [{ type: "text", text: "queued" }] }] },
				],
			},
		};
		const result = api.emitTurnEnd(event, ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[1]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]).toEqual(edit);
		expect(result.entries[1]?.firstKeptEntryId).toBe("msg-42");
		expect(result.entries[1]?.summary).toBe(HANDOFF);
		expect(details.estRetainedTokens).toBe(12_023);
		expect(details.estSavedTokens).toBe(107_977);
		expect(JSON.stringify(result.entries[1])).not.toContain("ORIGINAL");
	});

	test("review regression R3: handoff text block is not repeated beside new progress text", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-review-r3-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const event = checkpointTurn({ handoff: HANDOFF });
		event.message.content.splice(0, 0, { type: "text", text: HANDOFF }, { type: "text", text: "ETA Friday" });
		const result = api.emitTurnEnd(event, ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[0]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]?.firstKeptEntryId).toBeNull();
		expect(result.entries[0]?.summary).toBe(`${HANDOFF}\n\nETA Friday`);
		expect(details.estRetainedTokens).toBe(12_008);
		expect(details.estSavedTokens).toBe(107_992);
	});

	test("R2 mixed checkpoint with an oversized paired result is skipped at turn_end", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-r2-mixed-oversized-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 140_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const draft = api.emitTurnEnd(
			checkpointTurn({ text: "Progress", secondTool: { name: "bash", arguments: { command: "ls" }, resultText: "z".repeat(200_000) } }),
			ctx,
		);
		expect(draft).toBeUndefined();
		const skipped = logs(logDir).find((record) => record.event === "checkpoint_skipped");
		expect(skipped?.reason).toBe("low_roi_at_turn_end");
	});

	test("R7 discards queued checkpoint on aborted outcome", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-abort-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(api.emit("turn_end", { outcome: "aborted", messageEntryId: "m1", entries: [] }, ctx)).toBeUndefined();
	});

	test("R7 discards queued checkpoint on stopReason length", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-length-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(
			api.emit(
				"turn_end",
				{ outcome: "completed", message: { role: "assistant", stopReason: "length" }, messageEntryId: "m1", entries: [] },
				ctx,
			),
		).toBeUndefined();
	});

	test("R7 skips queued checkpoint when a compaction draft is already present", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-prior-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(
			api.emit(
				"turn_end",
				{ outcome: "completed", messageEntryId: "m1", entries: [{ type: "compaction", summary: "native", firstKeptEntryId: "n1" }] },
				ctx,
			),
		).toBeUndefined();
	});

	test("R7 skips queued checkpoint when messageEntryId is missing", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-noid-")));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(api.emit("turn_end", { outcome: "completed", entries: [] }, ctx)).toBeUndefined();
	});

	test("R8 meter uses model reserve ceiling, throttles and preserves structuredContent", () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-meter-"));
		const api = install(logDir);
		api.setSettings({
			compaction: {
				modelOverrides: { "openai-codex/gpt-6.2-sol": { reserveTokens: 240_000 } },
			},
		});
		const toolResult = (): Event => ({
			toolName: "bash",
			content: [{ type: "text", text: "x" }],
			structuredContent: { ok: true },
		});

		expect(api.emit("tool_result", toolResult(), makeCtx({ tokens: 59_000, contextWindow: 500_000, modelId: "gpt-6.2-sol" }))).toBeUndefined();

		const first = api.emit("tool_result", toolResult(), makeCtx({ tokens: 223_000, contextWindow: 500_000, modelId: "gpt-6.2-sol" })) as Record<string, unknown>;
		expect(lastText(first)).toBe("x\n[ctx: 223k/260k (86% of compact limit)]");
		expect(first.structuredContent).toEqual({ ok: true });

		for (const tokens of [224_000, 224_000, 224_000, 224_000]) {
			expect(
				api.emit("tool_result", toolResult(), makeCtx({ tokens, contextWindow: 500_000, modelId: "gpt-6.2-sol" })),
			).toBeUndefined();
		}
		const fifth = api.emit("tool_result", toolResult(), makeCtx({ tokens: 225_000, contextWindow: 500_000, modelId: "gpt-6.2-sol" })) as Record<string, unknown>;
		expect(lastText(fifth)).toContain("[ctx: 225k/260k");
		const crossed = api.emit("tool_result", toolResult(), makeCtx({ tokens: 235_000, contextWindow: 500_000, modelId: "gpt-6.2-sol" })) as Record<string, unknown>;
		expect(lastText(crossed)).toContain("[ctx: 235k/260k (90% of compact limit)]");
	});

	test("R8 provider/id override takes precedence over bare id", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-provider-")));
		api.setSettings({
			compaction: {
				modelOverrides: {
					"gpt-6.2-sol": { reserveTokens: 100_000 },
					"openai-codex/gpt-6.2-sol": { reserveTokens: 240_000 },
				},
			},
		});
		const patch = api.emit(
			"tool_result",
			{ toolName: "bash", content: [{ type: "text", text: "x" }] },
			makeCtx({ tokens: 223_000, contextWindow: 500_000, modelId: "gpt-6.2-sol" }),
		) as Record<string, unknown>;
		expect(lastText(patch)).toBe("x\n[ctx: 223k/260k (86% of compact limit)]");
	});

	test("checkpoint_applied resets the meter throttle", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-reset-meter-")));
		const branch: Event[] = [];
		const toolResult = (tokens: number) =>
			api.emit(
				"tool_result",
				{ toolName: "bash", content: [{ type: "text", text: "x" }] },
				makeCtx({ tokens, contextWindow: 500_000, branch }),
			) as Record<string, unknown> | undefined;
		expect(lastText(toolResult(223_000))).toContain("[ctx: 223k/484k (46% of compact limit)]");
		expect(toolResult(224_000)).toBeUndefined();
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION, branch });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const applied = api.emitTurnEnd(
			{ outcome: "completed", messageEntryId: "m-reset", entries: [] },
			ctx,
		) as { entries: Array<{ type: string }> };
		expect(applied.entries[0]?.type).toBe("compaction");
		expect(lastText(toolResult(224_000))).toContain("[ctx: 224k/484k (46% of compact limit)]");
	});

	test("R8 always shows the meter for context_checkpoint", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-always-")));
		const ctx = makeCtx({ tokens: 1_000, contextWindow: 500_000 });
		const patch = api.emit("tool_result", { toolName: "context_checkpoint", content: [{ type: "text", text: "queued" }] }, ctx) as Record<string, unknown>;
		expect(lastText(patch)).toContain("[ctx: 1k/484k");
	});

	test("R8 disabled compaction shows raw context window without compact-limit text", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-disabled-")));
		api.setSettings({ compaction: { enabled: false } });
		const patch = api.emit(
			"tool_result",
			{ toolName: "bash", content: [{ type: "text", text: "x" }] },
			makeCtx({ tokens: 223_000, contextWindow: 500_000 }),
		) as Record<string, unknown>;
		expect(lastText(patch)).toBe("x\n[ctx: 223k/500k (45%)]");
		expect(lastText(patch)).not.toContain("of compact limit");
	});

	test("R9 restores counters from getBranch and logs post_checkpoint_turn", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-counter-"));
		mkdirSync(logDir, { recursive: true });
		const api = install(logDir);
		const branch = [assistantTurn(0.4), assistantTurn(0.4), assistantTurn(0.4)];
		const entries = [...Array.from({ length: 10 }, () => assistantTurn(0.5)), assistantTurn(99, "aborted")];
		const ctx = makeCtx({ tokens: 100_000, projection: projection("p".repeat(400_000)), branch, entries, sessionId: "counter-session" });
		api.emit("session_start", { reason: "session_start" }, ctx);
		const init = logs(logDir).find((record) => record.event === "session_init");
		expect(init?.restoredTurns).toBe(3);
		expect(init?.restoredCost).toBe(1.2);

		for (let i = 0; i < 6; i++) {
			api.emit("turn_end", { outcome: "completed", entries: [] }, ctx);
		}
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const applied = api.emitTurnEnd(
			{ outcome: "completed", messageEntryId: "m10", entries: [], message: { role: "assistant", usage: { input: 100, cacheRead: 0, cacheWrite: 0, output: 20, cost: 1 } } },
			ctx,
		) as { entries: Array<{ type: string }> };
		expect(applied.entries[0]?.type).toBe("compaction");
		api.emitTurnEnd(
			{
				outcome: "completed",
				entries: [],
				message: { role: "assistant", usage: { input: 10_000, cacheRead: 5_000, cacheWrite: 0, output: 20, cost: 0.5 } },
			},
			makeCtx({ tokens: 20_000, branch, entries, sessionId: "counter-session" }),
		);
		const post = logs(logDir).find((record) => record.event === "post_checkpoint_turn");
		expect(post?.turnIndex).toBe(11);
		expect(post?.ctxBefore).toBe(100_000);
		expect(post?.ctxAfter).toBe(15_000);
		expect(post?.actualCtxDelta).toBe(-85_000);
	});

	test("trap: projection counts every non-system message, not only messages[0]", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-messages-")));
		const ctx = makeCtx({
			tokens: 100_000,
			projection: [
				{
					sourceEntry: { id: "compact-1", type: "compaction" },
					messages: [
						{ role: "system", content: "s".repeat(480_000) },
						{ role: "user", content: "a".repeat(400_000) },
					],
				},
			],
		});
		const result = await callTool(api, "context_checkpoint", { handoff: "handoff" }, ctx);
		expect(result.isError).toBeFalsy();
		expect(result.details?.estRetainedTokens as number).toBeLessThan(20_000);
		expect(result.details?.estSavedTokens as number).toBeGreaterThan(80_000);
	});

	test("D9 logs every required telemetry event", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-events-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 100_000, projection: LARGE_PROJECTION, sessionId: "events-session" });
		api.emit("session_start", { reason: "session_start" }, ctx);
		api.emit("session_tree", {}, ctx);
		api.emit("session_compact", {}, ctx);
		await callTool(api, "context_checkpoint", { handoff: "  " }, ctx);
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		api.emit("turn_end", { outcome: "aborted", entries: [] }, ctx);
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		api.emit(
			"turn_end",
			{ outcome: "completed", messageEntryId: "m1", entries: [{ type: "compaction", summary: "native", firstKeptEntryId: "n1" }] },
			ctx,
		);
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		api.emitTurnEnd({ outcome: "completed", messageEntryId: "m2", entries: [] }, ctx);
		api.emit("turn_end", { outcome: "completed", entries: [] }, ctx);
		api.emit("session_shutdown", {}, ctx);
		const seen = new Set(logs(logDir).map((record) => record.event));
		for (const name of [
			"session_init",
			"session_tree",
			"session_shutdown",
			"native_compaction",
			"turn_metrics",
			"checkpoint_rejected",
			"checkpoint_queued",
			"checkpoint_discarded",
			"checkpoint_skipped",
			"checkpoint_applied",
			"post_checkpoint_turn",
		]) {
			expect(seen.has(name)).toBe(true);
		}
		const metrics = logs(logDir).filter((record) => record.event === "turn_metrics");
		expect(metrics.every((record) => "effectiveCeiling" in record)).toBe(true);
	});

	test("R10 compaction draft from context-prune flows into herdr-on-compact turn_end", async () => {
		const { createHerdrOnCompactExtension } = await import("../extensions/herdr-on-compact");
		const api = install(mkdtempSync(join(tmpdir(), "cp-integration-")));
		createHerdrOnCompactExtension({
			env: { HERDR_ENV: "1" },
			runHdLs: () => "w1 worker busy w1:p2",
			readSkill: () => "SKILL BODY",
		})(api as never);
		const ctx = makeCtx({
			tokens: 120_000,
			projection: LARGE_PROJECTION,
			branch: [{ type: "message", message: { role: "user", content: "read herdr-delegate/SKILL.md" } }],
		});
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const result = api.emitTurnEnd(checkpointTurn({ text: "Progress", messageEntryId: "msg-99" }), ctx) as {
			entries: Array<Record<string, unknown>>;
		};
		expect(result.entries.length).toBe(2);
		expect(result.entries[0]?.type).toBe("compaction");
		expect(result.entries[0]?.firstKeptEntryId).toBeNull();
		expect(result.entries[0]?.summary).toBe(`${HANDOFF}\n\nProgress`);
		expect(result.entries[1]?.type).toBe("custom_message");
		expect(result.entries[1]?.customType).toBe("herdr-on-compact");
	});

	test("F4 queues an 18k handoff at 80,007 once and rejects its mixed turn form at turn_end", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-double-mixed-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 80_007, projection: projection("p".repeat(300_000)) });
		const handoff = "x".repeat(72_000);
		const result = await callTool(api, "context_checkpoint", { handoff }, ctx);
		expect(result.isError).toBeFalsy();
		expect(result.details?.ok).toBe(true);
		expect(result.details?.estRetainedTokens).toBe(30_000);
		expect(result.details?.estSavedTokens).toBe(50_007);
		const draft = api.emitTurnEnd(
			checkpointTurn({ handoff, secondTool: { name: "bash", arguments: { command: "ls" }, resultText: "ok" } }),
			ctx,
		);
		expect(draft).toBeUndefined();
		const skipped = logs(logDir).find((record) => record.event === "checkpoint_skipped");
		expect(skipped?.reason).toBe("low_roi_at_turn_end");
	});

	test("F4 standalone 18k handoff at 80,007 emits retain-none with single-copy ROI", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-double-standalone-")));
		const ctx = makeCtx({ tokens: 80_007, projection: projection("p".repeat(300_000)) });
		const handoff = "x".repeat(72_000);
		const queued = await callTool(api, "context_checkpoint", { handoff }, ctx);
		expect(queued.details?.estRetainedTokens).toBe(30_000);
		expect(queued.details?.estSavedTokens).toBe(50_007);
		const result = api.emitTurnEnd(checkpointTurn({ handoff }), ctx) as { entries: Record<string, unknown>[] };
		const details = (result.entries[0]?.details ?? {}) as Record<string, unknown>;
		expect(result.entries[0]?.firstKeptEntryId).toBeNull();
		expect(result.entries[0]?.summary).toBe(handoff);
		expect(details.estRetainedTokens).toBe(28_000);
		expect(details.estSavedTokens).toBe(52_007);
	});

	test("F5 counts compactionSummary, branchSummary and bashExecution tokens like Pi", async () => {
		const messages = (role: string) => [
			{ role: "system", content: "s".repeat(400_000) },
			{ role, summary: "c".repeat(136_000) },
			{ role: "bashExecution", command: "b".repeat(40_000), output: "o".repeat(56_000), excludeFromContext: false },
			{ role: "bashExecution", command: "b".repeat(40_000), output: "o".repeat(56_000), excludeFromContext: true },
			{ role: "user", content: "u".repeat(176_000) },
		];
		for (const role of ["compactionSummary", "branchSummary"]) {
			const api = install(mkdtempSync(join(tmpdir(), `cp-summary-${role}-`)));
			const ctx = makeCtx({ tokens: 120_000, projection: [{ messages: messages(role) }] });
			const result = await callTool(api, "context_checkpoint", { handoff: "h".repeat(4_000) }, ctx);
			expect(result.isError).toBeFalsy();
			expect(result.details?.estRetainedTokens).toBe(21_000);
			expect(result.details?.estSavedTokens).toBe(99_000);
		}
	});

	test("F4 skips a proposed checkpoint when a large toolResult survives the kept turn", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-kept-turn-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 140_000, projection: LARGE_PROJECTION });
		const queued = await callTool(api, "context_checkpoint", { handoff: "h".repeat(40_000) }, ctx);
		expect(queued.isError).toBeFalsy();
		const draft = api.emitTurnEnd(
			{
				outcome: "completed",
				messageEntryId: "m1",
				entries: [],
				message: { role: "assistant", content: [] },
				toolResults: [{ role: "toolResult", content: [{ type: "text", text: "z".repeat(200_000) }] }],
			},
			ctx,
		);
		expect(draft).toBeUndefined();
		const skipped = logs(logDir).find((record) => record.event === "checkpoint_skipped");
		expect(skipped?.reason).toBe("low_roi_at_turn_end");
	});

	test("F8 ignores an override registered for another provider", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-cross-provider-")));
		api.setSettings({ compaction: { modelOverrides: { "anthropic/claude-sonnet-4": { reserveTokens: 240_000 } } } });
		const patch = api.emit(
			"tool_result",
			{ toolName: "bash", content: [{ type: "text", text: "x" }] },
			makeCtx({ tokens: 223_000, contextWindow: 500_000, modelId: "anthropic/claude-sonnet-4", modelProvider: "openrouter" }),
		) as Record<string, unknown>;
		expect(lastText(patch)).toBe("x\n[ctx: 223k/484k (46% of compact limit)]");
	});

	test("F9 does not log an uncommitted draft as applied", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-uncommitted-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		api.emit("turn_end", { outcome: "completed", messageEntryId: "m1", entries: [] }, ctx);
		api.emit("message_end", { message: { role: "assistant", usage: { input: 100, cacheRead: 0, cacheWrite: 0, output: 10, cost: 0.2 } } }, ctx);
		const records = logs(logDir);
		expect(records.some((record) => record.event === "checkpoint_applied")).toBe(false);
		expect(records.some((record) => record.event === "post_checkpoint_turn")).toBe(false);
		expect(records.some((record) => record.event === "checkpoint_skipped" && record.reason === "uncommitted_at_turn_end")).toBe(true);
	});

	test("F9 confirms a committed draft before applied, post-turn telemetry and meter reset", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-committed-"));
		const api = install(logDir);
		const branch: Event[] = [];
		const toolResult = (tokens: number) =>
			api.emit(
				"tool_result",
				{ toolName: "bash", content: [{ type: "text", text: "x" }] },
				makeCtx({ tokens, contextWindow: 500_000, branch }),
			) as Record<string, unknown> | undefined;
		expect(lastText(toolResult(223_000))).toContain("[ctx: 223k/484k");
		expect(toolResult(224_000)).toBeUndefined();
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION, branch });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const draft = api.emitTurnEnd({ outcome: "completed", messageEntryId: "m1", entries: [] }, ctx) as { entries: Event[] };
		const details = (draft.entries[0]?.details ?? {}) as Record<string, unknown>;
		const checkpointId = String(details.checkpointId);
		expect(checkpointId).not.toBe("");
		expect(branch.some((entry) => (entry.details as Record<string, unknown> | undefined)?.checkpointId === checkpointId)).toBe(true);
		api.emit("message_end", { message: { role: "assistant", usage: { input: 10_000, cacheRead: 0, cacheWrite: 0, output: 20, cost: 0.5 } } }, ctx);
		const records = logs(logDir);
		const appliedIdx = records.findIndex((record) => record.event === "checkpoint_applied");
		const postIdx = records.findIndex((record) => record.event === "post_checkpoint_turn");
		expect(appliedIdx).toBeGreaterThan(-1);
		expect(postIdx).toBeGreaterThan(appliedIdx);
		expect(records[appliedIdx]?.checkpointId).toBe(checkpointId);
		expect(lastText(toolResult(224_000))).toContain("[ctx: 224k/484k (46% of compact limit)");
	});

	test("F10 low-ROI rejection advises a shorter handoff or deferring", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-guidance-")));
		const result = await callTool(api, "context_checkpoint", { handoff: "h".repeat(20_000) }, makeCtx({ tokens: 45_000 }));
		expect(result.isError).toBe(true);
		const text = (result.content as Array<{ text?: string }>)[0]?.text ?? "";
		expect(text).toContain("Shorten the handoff or defer the checkpoint until more context has accumulated.");
		expect(text).not.toContain("Include more completed work");
	});

	test("F2 herdr-on-compact loaded before context-prune injects on the next context", async () => {
		const { createHerdrOnCompactExtension } = await import("../extensions/herdr-on-compact");
		const api = createApi();
		createHerdrOnCompactExtension({
			env: { HERDR_ENV: "1" },
			runHdLs: () => "w1 worker busy w1:p2",
			readSkill: () => "SKILL BODY",
		})(api as never);
		createContextPruneExtension({ logDir: mkdtempSync(join(tmpdir(), "cp-load-order-")) })(api as never);
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		const result = api.emitTurnEnd(checkpointTurn({ text: "Progress", messageEntryId: "m1" }), ctx) as { entries: Array<Record<string, unknown>> };
		expect(result.entries.length).toBe(1);
		expect(result.entries[0]?.firstKeptEntryId).toBeNull();
		expect(result.entries[0]?.summary).toBe(`${HANDOFF}\n\nProgress`);
		const messages = [
			{ role: "compactionSummary", summary: `${HANDOFF}\n\nProgress`, timestamp: 1 },
			{ role: "user", content: "continue" },
		];
		const patched = api.emit("context_with_system", { messages }, ctx) as { messages: Event[] };
		expect(patched.messages.map((message) => message.role)).toEqual(["compactionSummary", "custom", "user"]);
		expect(patched.messages[1]?.customType).toBe("herdr-on-compact");
		expect(patched.messages[1]?.timestamp).toBe(1);
		expect(String(patched.messages[1]?.content)).toContain("SKILL BODY");
		expect(api.sent.length).toBe(0);
	});

	test("R1 enforces the exact 50k MIN_SAVED_TOKENS boundary", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r1-")));
		const low = await callTool(
			api,
			"context_checkpoint",
			{ handoff: "h".repeat(1_000) },
			makeCtx({ tokens: 76_249, projection: projection("p".repeat(200_000)) }),
		);
		expect(low.isError).toBe(true);
		expect(low.details?.reason).toBe("low_roi_checkpoint");
		expect(low.details?.estRetainedTokens).toBe(26_250);
		expect(low.details?.estSavedTokens).toBe(49_999);
		const high = await callTool(
			api,
			"context_checkpoint",
			{ handoff: "h".repeat(1_000) },
			makeCtx({ tokens: 76_250, projection: projection("p".repeat(200_000)) }),
		);
		expect(high.isError).toBeUndefined();
		expect(high.details?.ok).toBe(true);
		expect(high.details?.estRetainedTokens).toBe(26_250);
		expect(high.details?.estSavedTokens).toBe(50_000);
	});

	test("R2 tool guidance gates on high context and queued result bars a repeat call", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r2-")));
		const tool = api.tools.get("context_checkpoint") ?? {};
		const guidelines = (tool.promptGuidelines as string[]).join("\n");
		expect(guidelines).not.toContain("once per turn");
		expect(String(tool.description)).not.toContain("once per turn");
		expect(String(tool.description)).toContain("[ctx: ...]");
		expect(String(tool.description)).toContain("do not call on small contexts");
		expect(guidelines).toContain("[ctx: ...]");
		expect(guidelines).toContain("never again right after a checkpoint");
		expect(String(tool.description)).toContain("Call context_checkpoint as the only tool in its turn.");
		const queued = await callTool(api, "context_checkpoint", { handoff: HANDOFF }, makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION }));
		const text = (queued.content as Array<{ text?: string }>)[0]?.text ?? "";
		expect(text).toContain("Do not call context_checkpoint again on the next turn.");
	});

	test("R3 discards a queued checkpoint on stopReason error and aborted", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-r3-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION });
		for (const stopReason of ["error", "aborted"]) {
			const queued = await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
			expect(queued.isError).toBeFalsy();
			const result = api.emit("turn_end", { outcome: "completed", message: { role: "assistant", stopReason }, messageEntryId: "m1", entries: [] }, ctx);
			expect(result).toBeUndefined();
		}
		const discarded = logs(logDir).filter((record) => record.event === "checkpoint_discarded");
		expect(discarded.some((record) => record.reason === "stop_reason_error")).toBe(true);
		expect(discarded.some((record) => record.reason === "stop_reason_aborted")).toBe(true);
	});

	test("R4 session_tree restores counters and discards a pending checkpoint", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-r4-"));
		const api = install(logDir);
		const branch = Array.from({ length: 5 }, () => assistantTurn(0.1));
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION, branch, sessionId: "tree-session" });
		api.emit("session_start", { reason: "session_start" }, ctx);
		api.emit("turn_end", { outcome: "completed", entries: [] }, ctx);
		const queued = await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(queued.isError).toBeFalsy();
		const newBranch = [
			assistantTurn(0.25),
			{ type: "message", message: { role: "assistant", usage: { input: 90_000, cacheRead: 10_000, cacheWrite: 0, output: 100, cost: 0.25 } } },
		];
		const nextCtx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION, branch: newBranch, sessionId: "tree-session" });
		api.emit("session_tree", {}, nextCtx);
		const patch = api.emit("tool_result", { toolName: "bash", content: [{ type: "text", text: "x" }] }, makeCtx({ tokens: null, contextWindow: 500_000, branch: newBranch, sessionId: "tree-session" })) as Record<string, unknown>;
		expect(lastText(patch)).toContain("[ctx: 100k/484k");
		const records = logs(logDir);
		expect(records.some((record) => record.event === "checkpoint_discarded" && record.turnIndex === 6 && record.reason === "session_tree")).toBe(true);
		const tree = records.find((record) => record.event === "session_tree");
		expect(tree?.turnIndex).toBe(2);
		expect(tree?.restoredTurns).toBe(2);
		expect(tree?.restoredCost).toBe(0.5);
		api.emit("turn_end", { outcome: "completed", entries: [], message: { role: "assistant", usage: { input: 400, cacheRead: 0, cacheWrite: 0, output: 100, cost: 0.25 } } }, nextCtx);
		const metrics = logs(logDir).filter((record) => record.event === "turn_metrics");
		const last = metrics[metrics.length - 1];
		expect(last?.turnIndex).toBe(3);
		expect(last?.cumCost).toBe(0.5);
	});

	test("F1 session_tree back to a branch counts aborted assistant turns in restoredTurns", () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-f1-"));
		const api = install(logDir);
		const branch = [assistantTurn(0.25), assistantTurn(99, "aborted"), assistantTurn(0.25)];
		const otherBranch = [assistantTurn(0.1)];
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION, branch, sessionId: "f1-session" });
		const otherCtx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION, branch: otherBranch, sessionId: "f1-session" });
		api.emit("session_start", { reason: "session_start" }, ctx);
		api.emit("session_tree", {}, otherCtx);
		api.emit("session_tree", {}, ctx);
		const trees = logs(logDir).filter((record) => record.event === "session_tree");
		const tree = trees[trees.length - 1];
		expect(tree?.restoredTurns).toBe(3);
		expect(tree?.restoredCost).toBe(0.5);
		api.emit("turn_end", { outcome: "completed", entries: [], message: { role: "assistant", usage: { input: 400, cacheRead: 0, cacheWrite: 0, output: 100, cost: 0.25 } } }, ctx);
		const metrics = logs(logDir).filter((record) => record.event === "turn_metrics");
		const last = metrics[metrics.length - 1];
		expect(last?.turnIndex).toBe(4);
		expect(last?.cumCost).toBe(0.5);
	});

	test("calibration: checkpoint base overhead clamps at 24k and queues at 108k", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-overhead-24k-")));
		const result = await callTool(
			api,
			"context_checkpoint",
			{ handoff: HANDOFF },
			makeCtx({ tokens: 108_000, projection: projection("p".repeat(200_000)) }),
		);
		expect(result.isError).toBeFalsy();
		expect(result.details?.ok).toBe(true);
		expect(result.details?.estRetainedTokens).toBe(26_005);
		expect(result.details?.estSavedTokens).toBe(81_995);
	});

	test("calibration: low-ceiling meter requires 60k tokens except for context_checkpoint", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-low-ceiling-meter-")));
		api.setSettings({ compaction: { modelOverrides: { "openai-codex/gpt-6.2-sol": { reserveTokens: 240_000 } } } });
		const event = (toolName: string) => ({ toolName, content: [{ type: "text", text: "x" }] });
		expect(
			api.emit(
				"tool_result",
				event("bash"),
				makeCtx({ tokens: 59_000, contextWindow: 300_000, modelId: "gpt-6.2-sol" }),
			),
		).toBeUndefined();
		const high = api.emit(
			"tool_result",
			event("bash"),
			makeCtx({ tokens: 80_000, contextWindow: 300_000, modelId: "gpt-6.2-sol" }),
		) as Record<string, unknown>;
		expect(lastText(high)).toContain("[ctx: 80k/60k (133% of compact limit)]");
		const checkpoint = api.emit(
			"tool_result",
			event("context_checkpoint"),
			makeCtx({ tokens: 50_000, contextWindow: 300_000, modelId: "gpt-6.2-sol" }),
		) as Record<string, unknown>;
		expect(lastText(checkpoint)).toContain("[ctx: 50k/60k (83% of compact limit)]");
	});

	test("calibration: tool guidance frames checkpointing around phase-boundary ROI", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-roi-guidance-")));
		const tool = api.tools.get("context_checkpoint") ?? {};
		const description = String(tool.description);
		const guidelines = (tool.promptGuidelines as string[]).join("\n");
		for (const text of [description, guidelines]) {
			expect(text).toContain("phase boundary");
			expect(text).toContain("5–10");
			expect(text).toContain("do not wait for compact limit pressure");
		}
	});

	test("R1 ctxBefore 90k with ~1k handoff queues and tool_result at 62k emits meter", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r1-accept-")));
		const queued = await callTool(
			api,
			"context_checkpoint",
			{ handoff: "h".repeat(1_000) },
			makeCtx({ tokens: 90_000, projection: projection("p".repeat(200_000)) }),
		);
		expect(queued.isError).toBeFalsy();
		expect(queued.details?.ok).toBe(true);
		expect(queued.details?.estRetainedTokens).toBe(26_250);
		expect(queued.details?.estSavedTokens).toBe(63_750);
		const patch = api.emit(
			"tool_result",
			{ toolName: "bash", content: [{ type: "text", text: "x" }] },
			makeCtx({ tokens: 62_000, contextWindow: 500_000 }),
		) as Record<string, unknown>;
		expect(lastText(patch)).toBe("x\n[ctx: 62k/484k (13% of compact limit)]");
	});

	test("R2 active parallel workers do not block wave-boundary checkpoints when recorded in handoff", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r2-accept-")));
		const tool = api.tools.get("context_checkpoint") ?? {};
		const description = String(tool.description);
		const guidelines = (tool.promptGuidelines as string[]).join("\n");
		for (const text of [description, guidelines]) {
			expect(text).toContain("Active parallel workers or agents do NOT block a wave-boundary checkpoint");
			expect(text).toContain("each open lane's agent, worktree, PR, brief/payload path, and next step are captured in handoff");
		}
	});

	test("R3 rejects ctxBefore 65k with ~25k retained as low ROI", async () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-r3-accept-")));
		const result = await callTool(
			api,
			"context_checkpoint",
			{ handoff: HANDOFF },
			makeCtx({ tokens: 65_000, projection: projection("p".repeat(168_000)) }),
		);
		expect(result.isError).toBe(true);
		expect(result.details?.reason).toBe("low_roi_checkpoint");
		expect(result.details?.estRetainedTokens).toBe(25_005);
		expect(result.details?.estSavedTokens).toBe(39_995);
	});

	test("prompt-cache prefix: multi-turn fresh raw history replay stays prefix-stable", () => {
		const api = install(mkdtempSync(join(tmpdir(), "cp-prefix-")));
		expect(api.handlers.get("context") ?? []).toEqual([]);
		expect(api.handlers.get("context_with_system") ?? []).toEqual([]);
		expect(api.handlers.get("before_agent_start") ?? []).toEqual([]);
		const system: Event = { role: "system", content: "sys-zero" };
		const turnMessages = (n: number): Event[] => [
			{ role: "user", content: `user-${n}` },
			{ role: "assistant", content: [{ type: "text", text: `assistant-${n}` }] },
			{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: `result-${n}` }] },
		];
		const raw1: Event[] = [system, ...turnMessages(1)];
		const raw2: Event[] = [
			system,
			...turnMessages(1).slice(0, 2),
			{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "result-1\n[ctx: 62k/484k (13% of compact limit)]" }] },
			...turnMessages(2),
		];
		const raw3: Event[] = [
			system,
			...turnMessages(1).slice(0, 2),
			{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "result-1\n[ctx: 62k/484k (13% of compact limit)]" }] },
			...turnMessages(2).slice(0, 2),
			{ role: "toolResult", toolName: "bash", content: [{ type: "text", text: "result-2\n[ctx: 110k/484k (23% of compact limit)]" }] },
			...turnMessages(3),
		];
		const replay = (raw: Event[], tokens: number): Event[] => {
			const latest = raw[raw.length - 1];
			const patch = api.emit("tool_result", latest, makeCtx({ tokens, contextWindow: 500_000 })) as Record<string, unknown>;
			expect(patch).toBeDefined();
			return [...raw.slice(0, -1), { ...latest, content: patch.content }];
		};
		const turn1 = replay(raw1, 62_000);
		const turn2 = replay(raw2, 110_000);
		const turn3 = replay(raw3, 160_000);
		expect(turn2.slice(0, turn1.length)).toEqual(turn1);
		expect(turn3.slice(0, turn2.length)).toEqual(turn2);
		expect(turn1[turn1.length - 1]?.content).toEqual(raw2[3]?.content);
		expect((raw1[raw1.length - 1]?.content as Array<{ text?: string }>)[0]?.text).toBe("result-1");
	});

	test("R5 session_compact discards a pending checkpoint and stays quiet without one", async () => {
		const logDir = mkdtempSync(join(tmpdir(), "cp-r5-"));
		const api = install(logDir);
		const ctx = makeCtx({ tokens: 120_000, projection: LARGE_PROJECTION, sessionId: "compact-session" });
		api.emit("session_compact", {}, ctx);
		let records = logs(logDir);
		expect(records.some((record) => record.event === "native_compaction")).toBe(true);
		expect(records.filter((record) => record.event === "checkpoint_discarded").length).toBe(0);
		const queued = await callTool(api, "context_checkpoint", { handoff: HANDOFF }, ctx);
		expect(queued.isError).toBeFalsy();
		api.emit("session_compact", {}, ctx);
		records = logs(logDir);
		expect(records.some((record) => record.event === "checkpoint_discarded" && record.reason === "native_compaction")).toBe(true);
		expect(records.filter((record) => record.event === "native_compaction").length).toBe(2);
	});
});
