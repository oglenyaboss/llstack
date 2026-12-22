import { describe, expect, test } from "bun:test";
import { mkdtempSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createTimeAwarenessExtension } from "../experimental/time-awareness";

type Event = Record<string, unknown>;
type Ctx = Record<string, unknown>;
type Handler = (event: Event, ctx: Ctx) => unknown;

function createApi() {
	const handlers = new Map<string, Handler[]>();
	const api = {
		handlers,
		on(name: string, handler: Handler) {
			handlers.set(name, [...(handlers.get(name) ?? []), handler]);
		},
		emit(name: string, event: Event = {}, ctx: Ctx = {}) {
			let result: unknown;
			for (const handler of handlers.get(name) ?? []) {
				const next = handler(event, ctx);
				if (next !== undefined) result = next;
			}
			return result;
		},
	};
	return api;
}

function makeClock(startIso: string) {
	let t = Date.parse(startIso);
	return {
		now: () => new Date(t),
		set(iso: string) {
			t = Date.parse(iso);
		},
		advance(ms: number) {
			t += ms;
		},
		get ms() {
			return t;
		},
	};
}

function makeCtx(
	options: {
		modelId?: string;
		modelProvider?: string;
		sessionId?: string;
		sessionFile?: string;
		branch?: unknown[];
		entries?: unknown[];
	} = {},
) {
	const branch = options.branch ?? options.entries ?? [];
	const model =
		options.modelId !== undefined
			? { id: options.modelId, provider: options.modelProvider ?? "openai-codex" }
			: undefined;
	return {
		model,
		sessionManager: {
			getBranch: () => branch,
			getEntries: () => options.entries ?? branch,
			getSessionId: () => options.sessionId ?? "s1",
			getSessionFile: () => options.sessionFile ?? "/repo/s1.jsonl",
		},
	};
}

function tempLogDir(): string {
	return mkdtempSync(join(tmpdir(), "time-awareness-"));
}

function withCleanWorkerEnv<T>(fn: () => T): T {
	const prevAgent = process.env.HD_AGENT;
	const prevWorktree = process.env.HD_WORKTREE_NAME;
	delete process.env.HD_AGENT;
	delete process.env.HD_WORKTREE_NAME;
	try {
		return fn();
	} finally {
		if (prevAgent === undefined) delete process.env.HD_AGENT;
		else process.env.HD_AGENT = prevAgent;
		if (prevWorktree === undefined) delete process.env.HD_WORKTREE_NAME;
		else process.env.HD_WORKTREE_NAME = prevWorktree;
	}
}

function install(logDir: string, now: () => Date) {
	const api = createApi();
	createTimeAwarenessExtension({ logDir, now })(api as never);
	return api;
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

function bashResult(overrides: Event = {}): Event {
	return {
		toolName: "bash",
		toolCallId: "call-1",
		input: { command: "pytest" },
		content: [{ type: "text", text: "output" }],
		structuredContent: { exit_code: 0, wall_time_seconds: 45, truncated: false },
		...overrides,
	};
}

describe("time-awareness extension", () => {
	test("R1: fast bash, non-bash without gap, and nested calls are untouched", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T00:00:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx();
		api.emit("agent_start", {}, ctx);

		const fast = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "fast-1",
				input: { command: "echo ok" },
				structuredContent: { exit_code: 0, wall_time_seconds: 9.4, truncated: false },
			}),
			ctx,
		);
		expect(fast).toBeUndefined();

		const read = api.emit(
			"tool_result",
			{
				toolName: "read",
				toolCallId: "read-1",
				input: { path: "README.md" },
				content: [{ type: "text", text: "hello" }],
			},
			ctx,
		);
		expect(read).toBeUndefined();

		const nested = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "nested-1",
				parentToolCallId: "parent-1",
				input: { command: "lefthook run pre-push" },
				structuredContent: { exit_code: 0, wall_time_seconds: 120, truncated: false },
			}),
			ctx,
		);
		expect(nested).toBeUndefined();
		expect(readdirSync(logDir)).toEqual([]);
	});

	test("R2: slow bash patches last text block, preserves structuredContent, logs without nudge", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T00:00:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx();
		api.emit("agent_start", {}, ctx);
		clock.advance(50_000);

		const structured = { exit_code: 0, wall_time_seconds: 45, truncated: false };
		const event = bashResult({
			toolCallId: "slow-1",
			content: [
				{ type: "image", data: "abc" },
				{ type: "text", text: "output" },
			],
			structuredContent: structured,
		});
		const patch = api.emit("tool_result", event, ctx) as {
			content: Array<Record<string, unknown>>;
			structuredContent: unknown;
		};
		expect(patch).toBeDefined();
		expect(lastText(patch)).toBe("output\n[time: cmd 45s | run 50s]");
		expect(lastText(patch)).not.toContain("Note:");
		expect(patch.structuredContent).toEqual(structured);
		expect(patch.structuredContent).toBe(structured);
		expect(patch.content[0]).toEqual({ type: "image", data: "abc" });
		expect((event.content as Array<{ text?: string }>)[1]?.text).toBe("output");

		const records = logs(logDir);
		expect(records).toHaveLength(1);
		expect(records[0]).toMatchObject({
			event: "injected",
			toolName: "bash",
			cmdMs: 45_000,
			runElapsedMs: 50_000,
			nudgeSent: false,
			gapMs: null,
		});
	});

	test("R3: slow bash nudge fires at 60s and throttles for 5 minutes, resets on agent_start", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T00:00:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx();
		api.emit("agent_start", {}, ctx);

		clock.advance(485_000);
		const first = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "nudge-1",
				input: { command: "lefthook run pre-push" },
				structuredContent: { exit_code: 0, wall_time_seconds: 485, truncated: false },
			}),
			ctx,
		);
		expect(lastText(first)).toBe(
			"output\n[time: cmd 8m05s | run 8m05s]\nNote: this command took 8m05s. Keep all required checks, but consider whether the next step can run a narrower target, parallelize, diagnose why it is slow, or use background/explicit timeout.",
		);

		clock.advance(120_000 + 70_000);
		const second = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "nudge-2",
				input: { command: "pytest" },
				structuredContent: { exit_code: 0, wall_time_seconds: 70, truncated: false },
			}),
			ctx,
		);
		expect(lastText(second)).toBe("output\n[time: cmd 1m10s | run 11m15s]");
		expect(lastText(second)).not.toContain("Note:");

		clock.advance(300_000 - 120_000);
		const third = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "nudge-3",
				input: { command: "pytest" },
				structuredContent: { exit_code: 0, wall_time_seconds: 70, truncated: false },
			}),
			ctx,
		);
		expect(lastText(third)).toContain("Note:");
		expect(lastText(third)).toContain("this command took 1m10s");

		const records = logs(logDir);
		expect(records.map((r) => r.nudgeSent)).toEqual([true, false, true]);

		api.emit("agent_start", {}, ctx);
		clock.advance(65_000);
		const freshRun = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "nudge-4",
				input: { command: "pytest" },
				structuredContent: { exit_code: 0, wall_time_seconds: 65, truncated: false },
			}),
			ctx,
		);
		expect(lastText(freshRun)).toContain("Note:");
		expect(lastText(freshRun)).toContain("this command took 1m05s");
	});

	test("R4: hd wait and hd ask get timing but never the nudge", () => {
		for (const command of [
			"./skills/herdr-delegate/hd wait worker-1 --timeout 540000",
			"$HD ask scout @brief.md",
		]) {
			const logDir = tempLogDir();
			const clock = makeClock("2026-12-22T00:00:00.000Z");
			const api = install(logDir, clock.now);
			const ctx = makeCtx();
			api.emit("agent_start", {}, ctx);
			clock.advance(540_000);
			const patch = api.emit(
				"tool_result",
				bashResult({
					toolCallId: "hd-1",
					input: { command },
					structuredContent: { exit_code: 0, wall_time_seconds: 540, truncated: false },
				}),
				ctx,
			);
			expect(lastText(patch)).toBe("output\n[time: cmd 9m00s | run 9m00s]");
			expect(lastText(patch)).not.toContain("Note:");
			const records = logs(logDir);
			expect(records).toHaveLength(1);
			expect(records[0]).toMatchObject({ isHdWait: true, nudgeSent: false });
		}
	});

	test("R5: user-pause gap is injected once and combines with slow bash", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T02:48:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx({
			branch: [{ type: "message", message: { timestamp: "2026-12-22T02:48:00.000Z" } }],
		});
		api.emit("session_start", { reason: "startup" }, ctx);
		clock.set("2026-12-22T14:40:00.000Z");
		api.emit("agent_start", {}, ctx);

		const first = api.emit(
			"tool_result",
			{
				toolName: "read",
				toolCallId: "gap-read-1",
				input: { path: "README.md" },
				content: [{ type: "text", text: "data" }],
			},
			ctx,
		);
		expect(lastText(first)).toBe("data\n[time: gap 11h52m | 2026-12-22 14:40 UTC]");

		const second = api.emit(
			"tool_result",
			{
				toolName: "read",
				toolCallId: "gap-read-2",
				input: { path: "AGENTS.md" },
				content: [{ type: "text", text: "more" }],
			},
			ctx,
		);
		expect(second).toBeUndefined();

		const records = logs(logDir);
		expect(records).toHaveLength(1);
		expect(records[0]).toMatchObject({ gapMs: 42_720_000, toolName: "read" });

		const clock2 = makeClock("2026-12-22T15:00:00.000Z");
		const api2 = install(tempLogDir(), clock2.now);
		api2.emit("session_start", { reason: "startup" }, ctx);
		api2.emit("agent_start", {}, ctx);
		api2.emit("agent_end", {}, ctx);
		clock2.advance(35 * 60_000);
		api2.emit("agent_start", {}, ctx);
		clock2.advance(65_000);
		const combined = api2.emit(
			"tool_result",
			bashResult({
				toolCallId: "gap-bash-1",
				input: { command: "pytest" },
				structuredContent: { exit_code: 0, wall_time_seconds: 65, truncated: false },
			}),
			ctx,
		);
		expect(lastText(combined)).toContain(
			"[time: cmd 1m05s | run 1m05s | gap 35m00s | 2026-12-22 15:36 UTC]",
		);
	});

	test("R6: duration falls back to tool_execution_start and cleans up on tool_execution_end", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T00:00:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx();

		api.emit("tool_execution_start", { toolCallId: "fallback-1", toolName: "bash", args: {} }, ctx);
		clock.advance(15_000);
		const patch = api.emit(
			"tool_result",
			{
				toolName: "bash",
				toolCallId: "fallback-1",
				input: { command: "sleep 15" },
				content: [{ type: "text", text: "done" }],
			},
			ctx,
		);
		expect(lastText(patch)).toBe("done\n[time: cmd 15s | run 15s]");

		api.emit("tool_execution_start", { toolCallId: "cleanup-1", toolName: "bash", args: {} }, ctx);
		clock.advance(5_000);
		api.emit("tool_execution_end", { toolCallId: "cleanup-1", toolName: "bash" }, ctx);
		clock.advance(20_000);
		const afterEnd = api.emit(
			"tool_result",
			{
				toolName: "bash",
				toolCallId: "cleanup-1",
				input: { command: "sleep 5" },
				content: [{ type: "text", text: "done" }],
			},
			ctx,
		);
		expect(afterEnd).toBeUndefined();
	});

	test("R7: telemetry records timeout/cache/model and write errors do not break patching", () => {
		withCleanWorkerEnv(() => {
			const logDir = tempLogDir();
			const clock = makeClock("2026-12-22T00:00:00.000Z");
			const api = install(logDir, clock.now);
			const ctx = makeCtx({ modelId: "gpt-6.3-astra", modelProvider: "openai-codex" });
			api.emit("agent_start", {}, ctx);
			api.emit(
			"message_end",
			{ message: { role: "assistant", usage: { input: 1000, cacheRead: 9000, cacheWrite: 0, output: 100 } } },
			ctx,
			);
			clock.advance(20_000);
			const patch = api.emit(
			"tool_result",
			bashResult({
			toolCallId: "telemetry-1",
			input: { command: "pytest", timeout: 120 },
			structuredContent: { exit_code: 0, wall_time_seconds: 20, truncated: false },
			}),
			ctx,
			);
			expect(lastText(patch)).toBe("output\n[time: cmd 20s | run 20s]");
			const records = logs(logDir);
			expect(records).toHaveLength(1);
			expect(records[0]).toMatchObject({
			cacheHitPct: 90,
			hadExplicitTimeout: true,
			model: "openai-codex/gpt-6.3-astra",
			isWorker: false,
			cmdMs: 20_000,
			runElapsedMs: 20_000,
			gapMs: null,
			isHdWait: false,
			nudgeSent: false,
			});

			const dir = tempLogDir();
			const file = join(dir, "not-a-directory");
			writeFileSync(file, "x");
			const clock2 = makeClock("2026-12-22T00:00:00.000Z");
			const api2 = install(file, clock2.now);
			api2.emit("agent_start", {}, makeCtx());
			clock2.advance(20_000);
			let unwritable: unknown;
			expect(() => {
			unwritable = api2.emit(
			"tool_result",
			bashResult({
			toolCallId: "unwritable-1",
			structuredContent: { exit_code: 0, wall_time_seconds: 20, truncated: false },
			}),
			makeCtx(),
			);
			}).not.toThrow();
			expect(lastText(unwritable)).toBe("output\n[time: cmd 20s | run 20s]");

		});
	});

	test("R8: experiment note documents issue, sources, baseline numbers and criteria", () => {
		const path = join(import.meta.dir, "..", "experimental", "time-awareness.md");
		const markdown = readFileSync(path, "utf8");
		expect(markdown.length).toBeGreaterThan(0);
		expect(/[а-яА-Я]/.test(markdown)).toBe(true);
		for (const needle of [
			"issues/133",
			"time_reminder.rs",
			"prompting-claude-opus-5-6",
			"2510.23853",
			"9,384",
			"85.6%",
			"9.2%",
		]) {
			expect(markdown).toContain(needle);
		}
	});

	test("fix 1: bash without agent_start or tool_execution_start reports cmd as run, not epoch hours", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T00:00:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx();
		const patch = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "no-run-start",
				structuredContent: { exit_code: 0, wall_time_seconds: 45, truncated: false },
			}),
			ctx,
		);
		expect(lastText(patch)).toBe("output\n[time: cmd 45s | run 45s]");
		const records = logs(logDir);
		expect(records).toHaveLength(1);
		expect(records[0]).toMatchObject({ cmdMs: 45_000, runElapsedMs: 45_000 });
	});

	test("fix 2: session id and file resolve from ctx when session_start was not emitted", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T00:00:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx({
			sessionId: "worker-abc",
			sessionFile: "/cache/sessions/hc_t3/pi-sessions/w-1.jsonl",
		});
		const patch = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "no-session-start",
				structuredContent: { exit_code: 0, wall_time_seconds: 20, truncated: false },
			}),
			ctx,
		);
		expect(lastText(patch)).toBe("output\n[time: cmd 20s | run 20s]");
		expect(readdirSync(logDir)).toEqual(["worker-abc.jsonl"]);
		const records = logs(logDir);
		expect(records).toHaveLength(1);
		expect(records[0]).toMatchObject({
			sessionId: "worker-abc",
			isWorker: true,
			cmdMs: 20_000,
			runElapsedMs: 20_000,
		});
	});

	test("F1: quoted hd commands and comments are classified correctly", () => {
		for (const command of ['"$HD" wait a', '"./skills/herdr-delegate/hd" ask a @brief.md']) {
			const logDir = tempLogDir();
			const clock = makeClock("2026-12-22T00:00:00.000Z");
			const api = install(logDir, clock.now);
			const ctx = makeCtx();
			api.emit("agent_start", {}, ctx);
			clock.advance(90_000);
			const patch = api.emit(
				"tool_result",
				bashResult({
					toolCallId: "hd-quoted-1",
					input: { command },
					structuredContent: { exit_code: 0, wall_time_seconds: 90, truncated: false },
				}),
				ctx,
			);
			expect(lastText(patch)).toBe("output\n[time: cmd 1m30s | run 1m30s]");
			expect(lastText(patch)).not.toContain("Note:");
			expect(logs(logDir)[0]).toMatchObject({ isHdWait: true, nudgeSent: false });
		}

		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T00:00:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx();
		api.emit("agent_start", {}, ctx);
		clock.advance(90_000);
		const patch = api.emit(
			"tool_result",
			bashResult({
				toolCallId: "comment-1",
				input: { command: "just check # hd wait next" },
				structuredContent: { exit_code: 0, wall_time_seconds: 90, truncated: false },
			}),
			ctx,
		);
		expect(lastText(patch)).toContain("Note:");
		expect(logs(logDir)[0]).toMatchObject({ isHdWait: false, nudgeSent: true });

		for (const [command, expected] of [
			["FOO=1 hd wait x", true],
			['cd /repo && "./hd" wait a', true],
			['echo "hd wait"', false],
			["pytest", false],
		] as Array<[string, boolean]>) {
			const dir = tempLogDir();
			const clock = makeClock("2026-12-22T00:00:00.000Z");
			const api = install(dir, clock.now);
			const ctx = makeCtx();
			api.emit("agent_start", {}, ctx);
			clock.advance(90_000);
			api.emit(
				"tool_result",
				bashResult({
					toolCallId: "hd-matrix-1",
					input: { command },
					structuredContent: { exit_code: 0, wall_time_seconds: 90, truncated: false },
				}),
				ctx,
			);
			expect(logs(dir)[0]).toMatchObject({ isHdWait: expected });
		}
	});

	test("F2: usage metadata entries do not seed lastActivityMs", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T12:04:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx({
			branch: [
				{ type: "message", message: { timestamp: "2026-12-22T12:00:00.000Z" } },
				{ type: "usage", kind: "cache_warm", timestamp: "2026-12-22T12:04:00.000Z" },
			],
		});
		api.emit("session_start", { reason: "startup" }, ctx);
		clock.set("2026-12-22T12:31:00.000Z");
		api.emit("agent_start", {}, ctx);
		const patch = api.emit(
			"tool_result",
			{
				toolName: "read",
				toolCallId: "usage-read-1",
				input: { path: "README.md" },
				content: [{ type: "text", text: "data" }],
			},
			ctx,
		);
		expect(lastText(patch)).toBe("data\n[time: gap 31m00s | 2026-12-22 12:31 UTC]");
	});

	test("F3: empty getBranch does not fall back to getEntries", () => {
		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T12:31:00.000Z");
		const api = install(logDir, clock.now);
		const ctx = makeCtx({
			branch: [],
			entries: [{ type: "message", message: { timestamp: "2026-12-22T12:00:00.000Z" } }],
		});
		api.emit("session_start", { reason: "startup" }, ctx);
		api.emit("agent_start", {}, ctx);
		const patch = api.emit(
			"tool_result",
			{
				toolName: "read",
				toolCallId: "empty-branch-1",
				input: { path: "README.md" },
				content: [{ type: "text", text: "data" }],
			},
			ctx,
		);
		expect(patch).toBeUndefined();
	});

	test("F4: rpc mode counts as worker even with a custom session path", () => {
		withCleanWorkerEnv(() => {
			const logDir = tempLogDir();
			const clock = makeClock("2026-12-22T00:00:00.000Z");
			const api = install(logDir, clock.now);
			const ctx = {
				...makeCtx({ sessionId: "rpc-1", sessionFile: "/tmp/custom-worker.jsonl" }),
				mode: "rpc",
			};
			clock.advance(20_000);
			api.emit(
				"tool_result",
				bashResult({
					toolCallId: "rpc-1",
					structuredContent: { exit_code: 0, wall_time_seconds: 20, truncated: false },
				}),
				ctx,
			);
			expect(logs(logDir)[0]).toMatchObject({ isWorker: true });
		});
	});

	test("trap: no forbidden hooks and image-only result gets a clean text block", () => {
		const api = createApi();
		createTimeAwarenessExtension()(api as never);
		for (const hook of ["before_agent_start", "context", "tool_call"]) {
			expect(api.handlers.get(hook) ?? []).toHaveLength(0);
		}

		const logDir = tempLogDir();
		const clock = makeClock("2026-12-22T00:00:00.000Z");
		const api2 = install(logDir, clock.now);
		const ctx = makeCtx({
			branch: [{ type: "message", message: { timestamp: "2026-12-22T00:00:00.000Z" } }],
		});
		api2.emit("session_start", { reason: "startup" }, ctx);
		clock.set("2026-12-22T00:31:00.000Z");
		api2.emit("agent_start", {}, ctx);
		const patch = api2.emit(
			"tool_result",
			{
				toolName: "read",
				toolCallId: "image-1",
				input: { path: "image.png" },
				content: [{ type: "image", data: "abc" }],
			},
			ctx,
		) as { content: Array<Record<string, unknown>> };
		expect(patch.content).toHaveLength(2);
		expect(patch.content[0]).toEqual({ type: "image", data: "abc" });
		expect(patch.content[1]).toEqual({
			type: "text",
			text: "[time: gap 31m00s | 2026-12-22 00:31 UTC]",
		});
	});
});
