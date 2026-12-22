import { describe, expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createHerdrOnCompactExtension, findSkillDir, isLeadSession } from "../extensions/herdr-on-compact";

type Event = Record<string, unknown>;
type Ctx = Record<string, unknown>;
type Handler = (event: Event, ctx: Ctx) => unknown;

const SKILL = "# Herdr delegate\nUse hd to brief workers.";
const ROSTER = "w1 worker working ctx=12k model=prov/m1";
const ROSTER_HEADER = "herdr-delegate: you are the lead; these agents are still running (name role status ctx model):";

function createApi() {
	const handlers = new Map<string, Handler[]>();
	const sent: Array<{ message: Record<string, unknown>; options: Record<string, unknown> }> = [];
	const api = {
		handlers,
		sent,
		on(name: string, handler: Handler) {
			handlers.set(name, [...(handlers.get(name) ?? []), handler]);
		},
		sendMessage(message: Record<string, unknown>, options: Record<string, unknown>) {
			sent.push({ message, options });
		},
		emit(name: string, event: Event, ctx: Ctx) {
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

function makeCtx(entries: unknown[] = []) {
	return {
		sessionManager: {
			getBranch: () => entries,
			getEntries: () => entries,
		},
	};
}

function readEntry(path: string) {
	return {
		type: "message",
		message: {
			role: "assistant",
			content: [{ type: "toolCall", name: "read", arguments: { path } }],
		},
	};
}

const SESSION_ENV_VARS = ["HC_TERMINAL_ID", "HERDR_ENV", "HD_SESSION"] as const;

function scrubbedEnv(overrides?: Record<string, string | undefined>): Record<string, string | undefined> {
	const env: Record<string, string | undefined> = {};
	for (const name of SESSION_ENV_VARS) {
		if (overrides && name in overrides) env[name] = overrides[name] ?? "";
	}
	return env;
}

function install(deps: Record<string, unknown>) {
	const api = createApi();
	const requested = deps.env as Record<string, string | undefined> | undefined;
	const env = requested ? scrubbedEnv(requested) : { HERDR_ENV: "1" };
	createHerdrOnCompactExtension({
		readSkill: () => SKILL,
		getGitBranch: () => "",
		...deps,
		env,
	})(api as never);
	return api;
}

describe("herdr-on-compact", () => {
	test("R1 all three session env vars unset or empty sends nothing even with a live roster", () => {
		for (const env of [{}, { HC_TERMINAL_ID: "", HERDR_ENV: "", HD_SESSION: "" }]) {
			const api = install({ env, runHdLs: () => ROSTER });
			api.emit("session_compact", {}, makeCtx([readEntry("/home/u/.agents/skills/herdr-delegate/SKILL.md")]));
			expect(api.sent.length).toBe(0);
		}
	});

	test("R1 HC_TERMINAL_ID with an active roster injects the roster and SKILL.md", () => {
		const api = install({ env: { HC_TERMINAL_ID: "t2" }, runHdLs: () => ROSTER });
		api.emit("session_compact", {}, makeCtx([readEntry("src/app.ts")]));
		expect(api.sent.length).toBe(1);
		expect(api.sent[0]?.message).toEqual({
			customType: "herdr-on-compact",
			display: false,
			content: `herdr-delegate: you are the lead; these agents are still running (name role status ctx model):\n${ROSTER}\n\n${SKILL}`,
		});
	});

	test("R1 HD_SESSION with idle-lead history and an empty roster injects SKILL.md", () => {
		const api = install({ env: { HD_SESSION: "s1" }, runHdLs: () => "" });
		api.emit("session_compact", {}, makeCtx([readEntry("/home/u/.agents/skills/herdr-delegate/SKILL.md")]));
		expect(api.sent.length).toBe(1);
		const content = api.sent[0]?.message.content as string;
		expect(content.startsWith("herdr-delegate: you are the lead (no agents currently running).")).toBe(true);
		expect(content.endsWith(SKILL)).toBe(true);
	});

	test("R1 HC_TERMINAL_ID with an empty roster and no lead history sends nothing", () => {
		const api = install({ env: { HC_TERMINAL_ID: "t2" }, runHdLs: () => "" });
		api.emit("session_compact", {}, makeCtx([readEntry("src/app.ts")]));
		expect(api.sent.length).toBe(0);
	});

	test("R1 subagent pane with empty hd ls and no Herdr history sends nothing", () => {
		const api = install({ runHdLs: () => "" });
		api.emit("session_compact", {}, makeCtx([readEntry("src/app.ts")]));
		expect(api.sent.length).toBe(0);
	});

	test("R1 HC_TERMINAL_ID also activates the context_with_system handler", () => {
		const api = install({ env: { HC_TERMINAL_ID: "t2" }, runHdLs: () => ROSTER });
		const ctx = makeCtx([{ id: "chc", type: "compaction", summary: "s", firstKeptEntryId: "m1" }]);
		const messages = [{ role: "compactionSummary", summary: "s", timestamp: 1 }, { role: "user", content: "hi" }];
		const patched = api.emit("context_with_system", { messages }, ctx) as { messages: Event[] };
		expect(patched.messages[1]?.customType).toBe("herdr-on-compact");
		expect(String(patched.messages[1]?.content)).toContain(ROSTER);
	});

	test("R2 active roster injects roster header, hd ls output and SKILL.md", () => {
		const api = install({ runHdLs: () => ROSTER });
		api.emit("session_compact", {}, makeCtx([readEntry("src/app.ts")]));
		expect(api.sent.length).toBe(1);
		expect(api.sent[0]?.options).toEqual({ triggerTurn: false });
		expect(api.sent[0]?.message).toEqual({
			customType: "herdr-on-compact",
			display: false,
			content: `herdr-delegate: you are the lead; these agents are still running (name role status ctx model):\n${ROSTER}\n\n${SKILL}`,
		});
	});

	test("R2 lead between waves injects idle header and SKILL.md", () => {
		const api = install({ runHdLs: () => "" });
		api.emit("session_compact", {}, makeCtx([readEntry("/home/u/.agents/skills/herdr-delegate/SKILL.md")]));
		expect(api.sent.length).toBe(1);
		const content = api.sent[0]?.message.content as string;
		expect(content.startsWith("herdr-delegate: you are the lead (no agents currently running). Keep following the delegation protocol below:\n\n")).toBe(true);
		expect(content.endsWith(SKILL)).toBe(true);
	});

	test("R1 non-empty git branch is injected before the skill block", () => {
		const api = install({ env: { HC_TERMINAL_ID: "t2" }, runHdLs: () => ROSTER, getGitBranch: () => "feat/demo" });
		api.emit("session_compact", {}, makeCtx([readEntry("src/app.ts")]));
		expect(api.sent.length).toBe(1);
		const content = api.sent[0]?.message.content as string;
		expect(content).toContain("Branch: feat/demo");
		expect(content.indexOf("Branch: feat/demo")).toBeLessThan(content.indexOf(`\n\n${SKILL}`));
		expect(content).toBe(`herdr-delegate: you are the lead; these agents are still running (name role status ctx model):\n${ROSTER}\nBranch: feat/demo\n\n${SKILL}`);
	});

	test("R1 empty git branch preserves the legacy format without a Branch line", () => {
		const api = install({ env: { HC_TERMINAL_ID: "t2" }, runHdLs: () => ROSTER, getGitBranch: () => "" });
		api.emit("session_compact", {}, makeCtx([readEntry("src/app.ts")]));
		expect(api.sent.length).toBe(1);
		const content = api.sent[0]?.message.content as string;
		expect(content).not.toContain("Branch:");
		expect(content).toBe(`herdr-delegate: you are the lead; these agents are still running (name role status ctx model):\n${ROSTER}\n\n${SKILL}`);
	});

	test("R1 throwing getGitBranch falls back to roster and skill without throwing", () => {
		const api = install({
			env: { HC_TERMINAL_ID: "t2" },
			runHdLs: () => ROSTER,
			getGitBranch: () => {
				throw new Error("git failed");
			},
		});
		expect(() => api.emit("session_compact", {}, makeCtx([readEntry("src/app.ts")]))).not.toThrow();
		expect(api.sent.length).toBe(1);
		const content = api.sent[0]?.message.content as string;
		expect(content).not.toContain("Branch:");
		expect(content).toContain(ROSTER);
		expect(content.endsWith(SKILL)).toBe(true);
	});

	test("R1 eligible fourth and fifth compactions inject normal guidance without a count-based warning", () => {
		for (const n of [4, 5]) {
			const api = install({ runHdLs: () => ROSTER, getGitBranch: () => "feat/demo" });
			const entries = Array.from({ length: n }, (_, i) => ({ id: `c${i + 1}`, type: "compaction", summary: "s", firstKeptEntryId: "m1" }));
			api.emit("session_compact", { compactionEntry: entries[n - 1] }, makeCtx(entries));
			expect(api.sent.length).toBe(1);
			const content = api.sent[0]?.message.content as string;
			expect(content).toBe(`${ROSTER_HEADER}\n${ROSTER}\nBranch: feat/demo\n\n${SKILL}`);
		}
	});

	test("R1 turn_end pending draft ahead of saved history injects normal guidance", () => {
		const api = install({ runHdLs: () => ROSTER, getGitBranch: () => "feat/demo" });
		const saved = Array.from({ length: 3 }, (_, i) => ({ id: `c${i + 1}`, type: "compaction", summary: "s", firstKeptEntryId: "m1" }));
		const draft = { id: "c4", type: "compaction", summary: "s", firstKeptEntryId: "m1" };
		const result = api.emit("turn_end", { outcome: "completed", entries: [draft] }, makeCtx(saved)) as { entries: Record<string, unknown>[] };
		expect(result.entries.length).toBe(2);
		expect(String(result.entries[1]?.content)).toBe(`${ROSTER_HEADER}\n${ROSTER}\nBranch: feat/demo\n\n${SKILL}`);
	});

	test("Trap five sequential context-prune drafts with a shared summary prefix each inject normal guidance", () => {
		let lsCalls = 0;
		const rosters = [1, 2, 3, 4, 5].map((i) => `w${i} worker working ctx=${i}k model=prov/m${i}`);
		const api = install({ runHdLs: () => rosters[lsCalls++] ?? "" });
		const branch: Record<string, unknown>[] = [];
		const ctx = makeCtx(branch);
		const summary = "x".repeat(150);
		const contents: string[] = [];
		for (let i = 1; i <= 5; i++) {
			const draft = {
				type: "compaction",
				summary,
				firstKeptEntryId: `m${i}`,
				details: { source: "context-prune", checkpointId: `cp${i}` },
			};
			const result = api.emit("turn_end", { outcome: "completed", entries: [draft] }, ctx) as {
				entries: Record<string, unknown>[];
			};
			expect(result.entries.length).toBe(2);
			expect(result.entries[0]?.type).toBe("compaction");
			expect(result.entries[1]?.type).toBe("custom_message");
			contents.push(String(result.entries[1]?.content));
			branch.push(...result.entries);
		}
		contents.forEach((content, idx) => {
			expect(content).toBe(`${ROSTER_HEADER}\n${rosters[idx]}\n\n${SKILL}`);
		});
		expect(lsCalls).toBe(5);
	});

	test("Trap session_compact pending c4 while branch ends at c3 sends a distinct second message", () => {
		const api = install({ runHdLs: () => ROSTER });
		const branch = Array.from({ length: 3 }, (_, i) => ({ id: `c${i + 1}`, type: "compaction", summary: "s", firstKeptEntryId: "m1" }));
		const ctx = makeCtx(branch);
		api.emit("session_compact", { compactionEntry: branch[2] }, ctx);
		expect(api.sent.length).toBe(1);
		api.emit("session_compact", { compactionEntry: { id: "c4", type: "compaction", summary: "s", firstKeptEntryId: "m1" } }, ctx);
		expect(api.sent.length).toBe(2);
		api.emit("session_compact", { compactionEntry: { id: "c4", type: "compaction", summary: "s", firstKeptEntryId: "m1" } }, ctx);
		expect(api.sent.length).toBe(2);
		for (const sent of api.sent) {
			expect(String(sent.message.content)).toBe(`${ROSTER_HEADER}\n${ROSTER}\n\n${SKILL}`);
		}
	});

	test("R2 an existing herdr-on-compact entry marks the session as a lead session", () => {
		expect(isLeadSession([{ type: "custom_message", customType: "herdr-on-compact", content: SKILL }])).toBe(true);
		const api = install({ runHdLs: () => "" });
		api.emit("session_compact", {}, makeCtx([{ type: "custom_message", customType: "herdr-on-compact", content: SKILL }]));
		expect(api.sent.length).toBe(1);
	});

	test("R3 turn_end appends a hidden custom message after a compaction draft", () => {
		const api = install({ runHdLs: () => ROSTER });
		const result = api.emit(
			"turn_end",
			{
				outcome: "completed",
				entries: [{ type: "compaction", summary: "s", firstKeptEntryId: "m1" }],
			},
			makeCtx([readEntry("src/app.ts")]),
		) as { entries: Record<string, unknown>[] };
		expect(result.entries.length).toBe(2);
		expect(result.entries[0]?.type).toBe("compaction");
		expect(result.entries[1]).toEqual({
			type: "custom_message",
			customType: "herdr-on-compact",
			display: false,
			content: `herdr-delegate: you are the lead; these agents are still running (name role status ctx model):\n${ROSTER}\n\n${SKILL}`,
		});
	});

	test("R3 turn_end is idempotent and skips non-completed outcomes", () => {
		const api = install({ runHdLs: () => ROSTER });
		const ctx = makeCtx([readEntry("src/app.ts")]);
		expect(
			api.emit(
				"turn_end",
				{
					outcome: "completed",
					entries: [
						{ type: "compaction", summary: "s", firstKeptEntryId: "m1" },
						{ type: "custom_message", customType: "herdr-on-compact", content: SKILL, display: false },
					],
				},
				ctx,
			),
		).toBeUndefined();
		expect(
			api.emit(
				"turn_end",
				{ outcome: "aborted", entries: [{ type: "compaction", summary: "s", firstKeptEntryId: "m1" }] },
				ctx,
			),
		).toBeUndefined();
		expect(api.emit("turn_end", { outcome: "completed", entries: [] }, ctx)).toBeUndefined();
	});

	test("missing SKILL.md in an idle lead session emits nothing", () => {
		const api = install({ runHdLs: () => "", readSkill: () => "" });
		api.emit("session_compact", {}, makeCtx([readEntry("/home/u/.agents/skills/herdr-delegate/SKILL.md")]));
		expect(api.sent.length).toBe(0);
	});

	test("turn_end with omitted outcome appends the hidden custom message", () => {
		const api = install({ runHdLs: () => ROSTER });
		const result = api.emit(
			"turn_end",
			{ entries: [{ type: "compaction", summary: "s", firstKeptEntryId: "m1" }] },
			makeCtx([readEntry("src/app.ts")]),
		) as { entries: Record<string, unknown>[] };
		expect(result.entries.length).toBe(2);
		expect(result.entries[1]?.type).toBe("custom_message");
		expect(result.entries[1]?.customType).toBe("herdr-on-compact");
	});

	test("D3 resolves the first candidate directory containing SKILL.md", () => {
		const root = mkdtempSync(join(tmpdir(), "herdr-skill-dir-"));
		const missing = join(root, "missing");
		const found = join(root, "found");
		mkdirSync(found, { recursive: true });
		writeFileSync(join(found, "SKILL.md"), SKILL);
		expect(findSkillDir([missing, found])).toBe(found);
		expect(findSkillDir([missing])).toBeNull();
		expect(findSkillDir()).toBe(join(import.meta.dir, "../../../skills/herdr-delegate"));
	});

	test("R11 install and readme document herdr-on-compact and checkpoint-based context-prune", () => {
		const root = join(import.meta.dir, "../../../");
		const install = readFileSync(join(root, "harnesses/pi/INSTALL.md"), "utf8");
		const section = install.split("## 3. Local extensions")[1]?.split("## 4.")[0] ?? "";
		expect(section).toContain("herdr-on-compact.ts");
		const readme = readFileSync(join(root, "README.md"), "utf8");
		const extensionsRow = readme.split("\n").find((line) => line.includes("| [harnesses/pi/extensions]")) ?? "";
		expect(extensionsRow).toContain("herdr-on-compact.ts");
		expect(readme).toContain("checkpoint-based");
	});

	test("trap: hd ls ENOENT on a lead session still injects the idle banner", () => {
		const api = install({
			runHdLs: () => {
				const error = new Error("ENOENT") as Error & { code: string };
				error.code = "ENOENT";
				throw error;
			},
		});
		expect(() =>
			api.emit("session_compact", {}, makeCtx([readEntry("/home/u/.agents/skills/herdr-delegate/SKILL.md")])),
		).not.toThrow();
		expect(api.sent.length).toBe(1);
		expect((api.sent[0]?.message.content as string).startsWith("herdr-delegate: you are the lead (no agents currently running).")).toBe(true);
	});

	test("F1 context injects after a deferred native compaction message and persists once", () => {
		let lsCalls = 0;
		const api = install({
			runHdLs: () => {
				lsCalls += 1;
				return ROSTER;
			},
		});
		const branch = [{ id: "c1", type: "compaction", summary: "s", firstKeptEntryId: "m1" }];
		const ctx = makeCtx(branch);
		api.emit("session_compact", { compactionEntry: { id: "c1" } }, ctx);
		expect(api.sent.length).toBe(1);
		const content = api.sent[0]?.message.content;
		const messages = [
			{ role: "compactionSummary", summary: "s", timestamp: 1 },
			{ role: "assistant", content: [{ type: "toolCall", name: "bash", arguments: {} }] },
			{ role: "toolResult", content: [{ type: "text", text: "output" }] },
		];
		const patched = api.emit("context_with_system", { messages }, ctx) as { messages: Event[] };
		expect(patched.messages.map((message) => message.role)).toEqual(["compactionSummary", "custom", "assistant", "toolResult"]);
		expect(patched.messages[1]?.customType).toBe("herdr-on-compact");
		expect(patched.messages[1]?.content).toBe(content);
		expect(patched.messages[1]?.display).toBe(false);
		expect(patched.messages[1]?.timestamp).toBe(1);
		expect(api.sent.length).toBe(1);
		expect(lsCalls).toBe(1);
		expect(api.emit("context_with_system", { messages }, ctx)).toEqual(patched);
		expect(lsCalls).toBe(1);
	});

	test("F1 worker panes check hd ls once per compaction boundary and reset on session_tree", () => {
		let lsCalls = 0;
		const api = install({
			runHdLs: () => {
				lsCalls += 1;
				return "";
			},
		});
		const ctx = makeCtx([{ id: "c2", type: "compaction", summary: "s", firstKeptEntryId: "m1" }]);
		const messages = [{ role: "compactionSummary", summary: "s", timestamp: 1 }, { role: "user", content: "hi" }];
		expect(api.emit("context_with_system", { messages }, ctx)).toBeUndefined();
		expect(api.emit("context_with_system", { messages }, ctx)).toBeUndefined();
		expect(lsCalls).toBe(1);
		expect(api.sent.length).toBe(0);
		api.emit("session_tree", {}, ctx);
		expect(api.emit("context_with_system", { messages }, ctx)).toBeUndefined();
		expect(lsCalls).toBe(2);
	});

	test("F2 a draft committed after herdr loads is injected into the next request", () => {
		const api = install({ runHdLs: () => ROSTER });
		const ctx = makeCtx([{ id: "c3", type: "compaction", summary: "s", firstKeptEntryId: "m1" }]);
		const messages = [{ role: "compactionSummary", summary: "s", timestamp: 1 }, { role: "user", content: "continue" }];
		expect(api.sent.length).toBe(0);
		const patched = api.emit("context_with_system", { messages }, ctx) as { messages: Event[] };
		expect(patched.messages[1]).toMatchObject({ role: "custom", customType: "herdr-on-compact", display: false });
		expect(String(patched.messages[1]?.content)).toContain(ROSTER);
		expect(api.sent.length).toBe(0);
	});

	test("F3 unresolved skillDir fails closed without hd or a working-directory SKILL.md", () => {
		for (const skillDir of [null, ""]) {
			let hdCalls = 0;
			let readCalls = 0;
			const api = install({
				skillDir,
				runHdLs: () => {
					hdCalls += 1;
					return ROSTER;
				},
				readSkill: () => {
					readCalls += 1;
					return SKILL;
				},
			});
			api.emit("session_compact", {}, makeCtx([readEntry("/home/u/.agents/skills/herdr-delegate/SKILL.md")]));
			expect(api.sent.length).toBe(0);
			expect(hdCalls).toBe(0);
			expect(readCalls).toBe(0);
		}
	});

	test("F6 incidental path mentions and unrelated skill reads are not lead evidence", () => {
		const bash = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "bash", arguments: { command: "git diff --name-only -- /skills/herdr-delegate/SKILL.md" } }],
			},
		};
		const otherSkill = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "read", arguments: { path: "/skills/not-herdr-delegate/SKILL.md" } }],
			},
		};
		const wrappedRead = { type: "toolCall", name: "read", arguments: { command: "cat /skills/herdr-delegate/SKILL.md" } };
		expect(isLeadSession([bash, otherSkill, wrappedRead])).toBe(false);
		expect(isLeadSession([{ type: "custom_message", customType: "other", content: SKILL }])).toBe(false);
	});

	test("F7 persisted skill commands and tool-result bodies count as lead evidence", () => {
		const skillCommand = {
			type: "message",
			message: { role: "user", content: [{ type: "text", text: '<skill name="herdr-delegate" location="/tmp/SKILL.md">\nPROTOCOL\n</skill>' }] },
		};
		const toolResult = {
			type: "message",
			message: { role: "toolResult", content: [{ type: "text", text: "Reading skill:\n---\nname: herdr-delegate\ndescription: lead protocol\n---\n" }] },
		};
		const readFile = {
			type: "message",
			message: { role: "assistant", content: [{ type: "toolCall", name: "read_file", arguments: { file_path: "C:\\skills\\herdr-delegate\\SKILL.md" } }] },
		};
		expect(isLeadSession([skillCommand])).toBe(true);
		expect(isLeadSession([toolResult])).toBe(true);
		expect(isLeadSession([readFile])).toBe(true);
	});

	test("R1 codemode toolResult with JSON-escaped frontmatter is lead evidence", () => {
		const lf = {
			type: "message",
			message: {
				role: "toolResult",
				toolName: "codemode",
				content: [{ type: "text", text: '==> text 1/2 <==\n{"status":"fulfilled","value":"---\\nname: herdr-delegate\\ndescription: \\"Lead mode\\""}' }],
			},
		};
		const crlf = {
			type: "message",
			message: {
				role: "toolResult",
				toolName: "codemode",
				content: [{ type: "text", text: '{"status":"fulfilled","value":"---\\r\\nname: herdr-delegate\\r\\ndescription: x"}' }],
			},
		};
		expect(isLeadSession([lf])).toBe(true);
		expect(isLeadSession([crlf])).toBe(true);
	});

	test("R2 codemode tools.read of the skill is lead evidence", () => {
		const entry = {
			type: "message",
			message: {
				role: "assistant",
				content: [
					{
						type: "toolCall",
						name: "codemode",
						arguments: { code: 'const p=await Promise.allSettled([tools.read({path:"/home/u/.agents/skills/herdr-delegate/SKILL.md",offset:null,limit:null})])' },
					},
				],
			},
		};
		expect(isLeadSession([entry])).toBe(true);
		const windows = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: 'await tools.read_file({file_path:"C:\\\\skills\\\\herdr-delegate\\\\SKILL.md"})' } }],
			},
		};
		expect(isLeadSession([windows])).toBe(true);
		const singleQuoted = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: "await tools.read({path:'/x/herdr-delegate/SKILL.md'})" } }],
			},
		};
		expect(isLeadSession([singleQuoted])).toBe(true);
		const backtick = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: 'await tools.read({path:`/x/herdr-delegate/SKILL.md`})' } }],
			},
		};
		expect(isLeadSession([backtick])).toBe(true);
	});

	test("R3 codemode non-read and unrelated paths are not lead evidence", () => {
		const bashOnly = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: 'await tools.bash({command:"git diff -- /skills/herdr-delegate/SKILL.md"})' } }],
			},
		};
		const sibling = {
			type: "message",
			message: {
				role: "assistant",
				content: [
					{
						type: "toolCall",
						name: "codemode",
						arguments: { code: 'await Promise.allSettled([tools.read({path:"src/a.ts"}), tools.bash({command:"/skills/herdr-delegate/SKILL.md"})])' },
					},
				],
			},
		};
		const otherSkill = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: 'await tools.read({path:"/skills/not-herdr-delegate/SKILL.md"})' } }],
			},
		};
		expect(isLeadSession([bashOnly])).toBe(false);
		expect(isLeadSession([sibling])).toBe(false);
		expect(isLeadSession([otherSkill])).toBe(false);
	});

	test("Trap codemode toolResult without frontmatter is not lead evidence", () => {
		const entry = {
			type: "message",
			message: { role: "toolResult", content: [{ type: "text", text: '{"output":"M skills/herdr-delegate/SKILL.md"}' }] },
		};
		expect(isLeadSession([entry])).toBe(false);
	});

	test("F1 codemode scanner ignores tool mentions inside strings and comments", () => {
		const inBashString = {
			type: "message",
			message: {
				role: "assistant",
				content: [
					{
						type: "toolCall",
						name: "codemode",
						arguments: { code: 'await tools.bash({command:\'rg "tools.read({path:\"/skills/herdr-delegate/SKILL.md\"})" tests/\'})' },
					},
				],
			},
		};
		const inComment = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: '// tools.read({path:"/skills/herdr-delegate/SKILL.md"})\nawait tools.bash({command:"ls"})' } }],
			},
		};
		const inBlockComment = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: '/* tools.read({path:"/skills/herdr-delegate/SKILL.md"}) */ await tools.bash({command:"ls"})' } }],
			},
		};
		expect(isLeadSession([inBashString])).toBe(false);
		expect(isLeadSession([inComment])).toBe(false);
		expect(isLeadSession([inBlockComment])).toBe(false);
	});

	test("F4 codemode scanner rejects concatenated path values", () => {
		const entry = {
			type: "message",
			message: {
				role: "assistant",
				content: [
					{
						type: "toolCall",
						name: "codemode",
						arguments: { code: 'await tools.read({path:"/skills/herdr-delegate/SKILL.md" + ".bak"})' },
					},
				],
			},
		};
		expect(isLeadSession([entry])).toBe(false);
	});

	test("F3 codemode scanner accepts quoted path and file_path keys", () => {
		const doubleQuoted = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: "await tools.read({\"path\":\"/skills/herdr-delegate/SKILL.md\"})" } }],
			},
		};
		const singleQuotedWindows = {
			type: "message",
			message: {
				role: "assistant",
				content: [
					{
						type: "toolCall",
						name: "codemode",
						arguments: { code: "await tools.read_file({'file_path':'C:\\\\skills\\\\herdr-delegate\\\\SKILL.md'})" },
					},
				],
			},
		};
		const nestedBefore = {
			type: "message",
			message: {
				role: "assistant",
				content: [
					{
						type: "toolCall",
						name: "codemode",
						arguments: { code: 'await tools.read({opts:{a:1}, path:"/x/herdr-delegate/SKILL.md"})' },
					},
				],
			},
		};
		const interpolated = {
			type: "message",
			message: {
				role: "assistant",
				content: [{ type: "toolCall", name: "codemode", arguments: { code: 'await tools.read({path:`${dir}/herdr-delegate/SKILL.md`})' } }],
			},
		};
		expect(isLeadSession([doubleQuoted])).toBe(true);
		expect(isLeadSession([singleQuotedWindows])).toBe(true);
		expect(isLeadSession([nestedBefore])).toBe(true);
		expect(isLeadSession([interpolated])).toBe(false);
	});

	test("F2 escaped frontmatter in toolResult only counts for codemode", () => {
		const entry = (text: string, toolName: string) => ({
			type: "message",
			message: { role: "toolResult", toolName, content: [{ type: "text", text }] },
		});
		const prose = 'Troubleshooting note: codemode returned {"value":"---\\nname: herdr-delegate\\n"}';
		const jsonLine = '{"value":"---\\nname: herdr-delegate\\n"}';
		const pretty = '==> text 1/1 <==\n{\n  "value": "---\\nname: herdr-delegate\\n"\n}';
		expect(isLeadSession([entry(prose, "read")])).toBe(false);
		expect(isLeadSession([entry(prose, "codemode")])).toBe(false);
		expect(isLeadSession([entry(jsonLine, "read")])).toBe(false);
		expect(isLeadSession([entry(jsonLine, "codemode")])).toBe(true);
		expect(isLeadSession([entry(pretty, "codemode")])).toBe(true);
	});

	test("R4 codemode-only lead evidence injects herdr-on-compact on session_compact", () => {
		const api = install({ runHdLs: () => "" });
		const entry = {
			type: "message",
			message: {
				role: "assistant",
				content: [
					{
						type: "toolCall",
						name: "codemode",
						arguments: { code: 'const p=await Promise.allSettled([tools.read({path:"/home/u/.agents/skills/herdr-delegate/SKILL.md",offset:null,limit:null})])' },
					},
				],
			},
		};
		api.emit("session_compact", {}, makeCtx([entry]));
		expect(api.sent.length).toBe(1);
		const content = api.sent[0]?.message.content as string;
		expect(content.startsWith("herdr-delegate: you are the lead (no agents currently running). Keep following the delegation protocol below:\n\n")).toBe(true);
		expect(content.endsWith(SKILL)).toBe(true);
		expect(api.sent[0]?.message.customType).toBe("herdr-on-compact");
	});

	test("prompt-cache prefix: context_with_system preserves system messages and returns undefined when already injected", () => {
		const api = install({ runHdLs: () => ROSTER });
		expect(api.handlers.get("context") ?? []).toEqual([]);
		expect(api.handlers.get("context_with_system")?.length).toBe(1);
		const sys0: Event = { role: "system", content: "sys-zero" };
		const sysPatch: Event = { role: "system", content: "tools-patch" };
		const summary: Event = { role: "compactionSummary", summary: "s", timestamp: 777 };
		const user1: Event = { role: "user", content: "hi" };
		const patched = api.emit("context_with_system", { messages: [sys0, summary, user1, sysPatch] }, makeCtx()) as { messages: Event[] };
		expect(patched.messages.map((message) => message.role)).toEqual(["system", "compactionSummary", "custom", "user", "system"]);
		expect(patched.messages[0]).toBe(sys0);
		expect(patched.messages[4]).toBe(sysPatch);
		expect(patched.messages[2]?.customType).toBe("herdr-on-compact");
		expect(patched.messages[2]?.timestamp).toBe(777);

		const existingHerdr: Event = { role: "custom", customType: "herdr-on-compact", content: "already", display: false, timestamp: 777 };
		const persistedApi = install({ runHdLs: () => ROSTER });
		expect(
			persistedApi.emit("context_with_system", { messages: [sys0, summary, existingHerdr, user1, sysPatch] }, makeCtx()),
		).toBeUndefined();
	});

	test("prompt-cache prefix: synthetic restore timestamp derives deterministically from summary", () => {
		const scenarios: Array<{ summary: Event; expected: number }> = [
			{ summary: { role: "compactionSummary", summary: "s", timestamp: 777 }, expected: 777 },
			{ summary: { role: "compactionSummary", summary: "s" }, expected: 0 },
			{ summary: { role: "compactionSummary", summary: "s", timestamp: Number.NaN }, expected: 0 },
			{ summary: { role: "compactionSummary", summary: "s", timestamp: Number.POSITIVE_INFINITY }, expected: 0 },
		];
		for (const scenario of scenarios) {
			const api = install({ runHdLs: () => ROSTER });
			const patched = api.emit("context_with_system", { messages: [scenario.summary, { role: "user", content: "hi" }] }, makeCtx()) as { messages: Event[] };
			expect(patched.messages[1]?.customType).toBe("herdr-on-compact");
			expect(patched.messages[1]?.timestamp).toBe(scenario.expected);
		}
	});

	test("prompt-cache prefix: context_with_system replay keeps growing raw histories prefix-stable", () => {
		let lsCalls = 0;
		let branchCalls = 0;
		const api = install({
			runHdLs: () => {
				lsCalls += 1;
				return lsCalls === 1 ? "w1 worker working ctx=12k model=prov/m1" : "w2 worker working ctx=20k model=prov/m2";
			},
			getGitBranch: () => {
				branchCalls += 1;
				return branchCalls === 1 ? "feat/a" : "feat/b";
			},
		});
		const makeTurnCtx = (branch: unknown[], tokens: number) => ({
			...makeCtx(branch),
			getContextUsage: () => ({ tokens, contextWindow: 500_000 }),
		});
		const sys0: Event = { role: "system", content: "sys-zero" };
		const summary: Event = { role: "compactionSummary", summary: "s", timestamp: 777 };
		const user1: Event = { role: "user", content: "one" };
		const assistant1: Event = {
			role: "assistant",
			content: [{ type: "text", text: "a1" }],
			usage: { input: 10_000, output: 2_000, cacheRead: 0, cacheWrite: 0, totalTokens: 12_000 },
		};
		const toolResult1: Event = { role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok" }] };
		const sysPatch: Event = { role: "system", content: "tools-patch" };
		const user2: Event = { role: "user", content: "two" };
		const assistant2: Event = {
			role: "assistant",
			content: [{ type: "text", text: "a2" }],
			usage: { input: 30_000, output: 4_000, cacheRead: 12_000, cacheWrite: 0, totalTokens: 46_000 },
		};
		const user3: Event = { role: "user", content: "three" };
		const assistant3: Event = {
			role: "assistant",
			content: [{ type: "text", text: "a3" }],
			usage: { input: 55_000, output: 6_000, cacheRead: 46_000, cacheWrite: 0, totalTokens: 107_000 },
		};
		const branch1 = [{ id: "c1", type: "compaction", summary: "s", firstKeptEntryId: "m1" }];
		const branch2 = [...branch1, { id: "m2", type: "message", message: { role: "user", content: "two" } }];
		const branch3 = [...branch2, { id: "m3", type: "message", message: { role: "user", content: "three" } }];
		const raw1: Event[] = [sys0, summary, user1];
		const raw2: Event[] = [...raw1, assistant1, toolResult1, sysPatch, user2];
		const raw3: Event[] = [...raw2, assistant2, user3];

		const turn1 = api.emit("context_with_system", { messages: raw1 }, makeTurnCtx(branch1, 30_000)) as { messages: Event[] };
		const turn2 = api.emit("context_with_system", { messages: raw2 }, makeTurnCtx(branch2, 55_000)) as { messages: Event[] };
		const turn3 = api.emit("context_with_system", { messages: raw3 }, makeTurnCtx(branch3, 82_000)) as { messages: Event[] };
		expect(turn2.messages.slice(0, turn1.messages.length)).toEqual(turn1.messages);
		expect(turn3.messages.slice(0, turn2.messages.length)).toEqual(turn2.messages);
		expect(turn1.messages[0]).toBe(sys0);
		expect(turn2.messages[6]).toBe(sysPatch);
		expect(lsCalls).toBe(1);
		expect(branchCalls).toBe(1);
		expect(api.sent.length).toBe(0);
		expect(api.emit("context_with_system", { messages: turn1.messages }, makeTurnCtx(branch1, 30_000))).toBeUndefined();
		const raw4: Event[] = [...raw3, assistant3];
		const turn4 = api.emit("context_with_system", { messages: raw4 }, makeTurnCtx(branch3, 82_000)) as { messages: Event[] };
		expect(turn4.messages.slice(0, turn3.messages.length)).toEqual(turn3.messages);
	});

	test("prompt-cache prefix: deferred session_compact flush stays prefix-stable across turns", () => {
		const api = install({ runHdLs: () => ROSTER });
		const branch = [{ id: "c1", type: "compaction", summary: "s", firstKeptEntryId: "m1" }];
		const ctx = makeCtx(branch);
		api.emit("session_compact", { compactionEntry: { id: "c1" } }, ctx);
		expect(api.sent.length).toBe(1);
		const content = api.sent[0]?.message.content;
		const sys0: Event = { role: "system", content: "sys-zero" };
		const summary: Event = { role: "compactionSummary", summary: "s", timestamp: 1 };
		const keptAssistant: Event = { role: "assistant", content: [{ type: "toolCall", name: "bash", arguments: {} }] };
		const keptToolResult: Event = { role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok" }] };
		const raw1: Event[] = [sys0, summary, keptAssistant, keptToolResult];

		const turn1 = api.emit("context_with_system", { messages: raw1 }, ctx) as { messages: Event[] };
		expect(turn1.messages.map((message) => message.role)).toEqual([
			"system",
			"compactionSummary",
			"custom",
			"assistant",
			"toolResult",
		]);
		expect(turn1.messages[2]).toMatchObject({ customType: "herdr-on-compact", content, display: false, timestamp: 1 });

		const a2: Event = { role: "assistant", content: [{ type: "text", text: "a2" }] };
		const tr2: Event = { role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok2" }] };
		const flushed: Event = { role: "custom", customType: "herdr-on-compact", content, display: false, timestamp: 9999 };
		const raw2: Event[] = [...raw1, a2, tr2, flushed];
		const turn2 = api.emit("context_with_system", { messages: raw2 }, ctx) as { messages: Event[] };
		expect(turn2.messages.slice(0, turn1.messages.length)).toEqual(turn1.messages);
		expect(turn2.messages.filter((message) => message.customType === "herdr-on-compact").length).toBe(1);

		const a3: Event = { role: "assistant", content: [{ type: "text", text: "a3" }] };
		const tr3: Event = { role: "toolResult", toolName: "bash", content: [{ type: "text", text: "ok3" }] };
		const raw3: Event[] = [...raw2, a3, tr3];
		const turn3 = api.emit("context_with_system", { messages: raw3 }, ctx) as { messages: Event[] };
		expect(turn3.messages.slice(0, turn2.messages.length)).toEqual(turn2.messages);
		expect(turn3.messages.filter((message) => message.customType === "herdr-on-compact").length).toBe(1);

		expect(api.emit("context_with_system", { messages: turn1.messages }, ctx)).toBeUndefined();
		expect(api.emit("context_with_system", { messages: turn2.messages }, ctx)).toBeUndefined();

		const user: Event = { role: "user", content: "hi" };
		const atRawAt = api.emit("context_with_system", { messages: [sys0, summary, flushed, user] }, ctx) as { messages: Event[] };
		expect(atRawAt.messages.map((message) => message.role)).toEqual(["system", "compactionSummary", "custom", "user"]);
		expect(atRawAt.messages[2]).toMatchObject({ customType: "herdr-on-compact", content, timestamp: 1 });

		const fresh = install({ runHdLs: () => ROSTER });
		const persisted: Event = { role: "custom", customType: "herdr-on-compact", content: "already", display: false, timestamp: 500 };
		const normalRaw: Event[] = [sys0, summary, persisted, user];
		expect(fresh.emit("context_with_system", { messages: normalRaw }, ctx)).toBeUndefined();
		expect(fresh.emit("context_with_system", { messages: normalRaw }, ctx)).toBeUndefined();

		for (const resetEvent of ["session_tree", "session_start"]) {
			const resetApi = install({ runHdLs: () => ROSTER });
			resetApi.emit("session_compact", { compactionEntry: { id: "c1" } }, ctx);
			resetApi.emit("context_with_system", { messages: raw1 }, ctx);
			resetApi.emit(resetEvent, {}, ctx);
			expect(resetApi.emit("context_with_system", { messages: normalRaw }, ctx)).toBeUndefined();
		}
	});

	test("prompt-cache prefix: post-compaction restore never splits toolCall/toolResult", () => {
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
			const api = install({ runHdLs: () => ROSTER });
			const patched = api.emit("context_with_system", { messages: scenario.messages }, makeCtx()) as { messages: Event[] };
			expect(patched.messages.length).toBe(scenario.messages.length + 1);
			expect(patched.messages[scenario.restoreIndex]?.customType).toBe("herdr-on-compact");
			expect(patched.messages[scenario.restoreIndex]?.timestamp).toBe(777);
			const toolCallIdx = patched.messages.findIndex(
				(message) =>
					message.role === "assistant" &&
					Array.isArray(message.content) &&
					(message.content as Array<Record<string, unknown>>).some((block) => block.type === "toolCall"),
			);
			const toolResultIdx = patched.messages.findIndex((message) => message.role === "toolResult");
			if (toolCallIdx >= 0 && toolResultIdx >= 0) {
				expect(scenario.restoreIndex > toolCallIdx && scenario.restoreIndex < toolResultIdx).toBe(false);
				expect(toolResultIdx).toBe(toolCallIdx + 1);
			}
			expect(api.emit("context_with_system", { messages: patched.messages }, makeCtx())).toBeUndefined();
		}
	});
});
