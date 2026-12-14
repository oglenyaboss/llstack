import { appendFileSync, readFileSync } from "node:fs";
import { createInterface } from "node:readline";
import { createLeadNotifyExtension } from "../extensions/lead-notify";

const handlers = new Map<string, Array<(event: any, ctx: any) => unknown>>();
const tools: Array<Record<string, any>> = [];
const entries: Array<Record<string, any>> = [];
const launches: string[][] = [];
const entriesFile = process.env.BRIDGE_ENTRIES_FILE || "";
if (entriesFile) {
	try {
		for (const line of readFileSync(entriesFile, "utf8").split("\n")) {
			if (line.trim()) entries.push(JSON.parse(line));
		}
	} catch {}
}
const pi: any = {
	on(name: string, handler: any) {
		handlers.set(name, [...(handlers.get(name) ?? []), handler]);
	},
	registerTool(tool: Record<string, any>) {
		tools.push(tool);
	},
	getActiveTools() {
		return tools.map((tool) => tool.name);
	},
	setActiveTools() {},
	appendEntry(customType: string, data: any) {
		const entry = { type: "custom", customType, data };
		entries.push(entry);
		if (entriesFile) appendFileSync(entriesFile, `${JSON.stringify(entry)}\n`);
	},
};
const deps: Record<string, unknown> = {
	argv: [],
	env: process.env,
	platform: "linux",
};
if (process.env.BRIDGE_HD_PATH === "null") deps.hdPath = null;
else if (process.env.BRIDGE_HD_PATH) deps.hdPath = process.env.BRIDGE_HD_PATH;
if (process.env.BRIDGE_SESSION) deps.sessionId = process.env.BRIDGE_SESSION;
if (process.env.BRIDGE_STANDALONE === "1") {
	deps.launch = (argv: string[]) => {
		launches.push([...argv]);
	};
}
if (process.env.BRIDGE_FOCUS_FILE) {
	const focusFile = process.env.BRIDGE_FOCUS_FILE;
	deps.focusProbe = () => {
		try {
			return readFileSync(focusFile, "utf8").trim() === "focused";
		} catch {
			return false;
		}
	};
}
if (process.env.BRIDGE_PROBE_FILE) {
	const probeFile = process.env.BRIDGE_PROBE_FILE;
	deps.worktreeStatus = () => {
		try {
			return JSON.parse(readFileSync(probeFile, "utf8"));
		} catch {
			return { status: 1, stdout: "" };
		}
	};
}
createLeadNotifyExtension(deps as never)(pi);
const ctx: any = {
	mode: "tui",
	cwd: process.env.BRIDGE_CWD || "/tmp/myproj",
	sessionManager: {
		getSessionId: () => process.env.BRIDGE_SESSION || "sess-1",
		getBranch: () => entries,
		getEntries: () => entries,
	},
	isIdle: () => true,
	hasPendingMessages: () => false,
};
async function emit(name: string, event: any) {
	let result: unknown;
	for (const handler of handlers.get(name) ?? []) result = await handler(event, ctx);
	return result;
}
function assistant(text: string, extra: Record<string, unknown> = {}) {
	return {
		message: {
			role: "assistant",
			content: [{ type: "text", text }],
			stopReason: "stop",
			...extra,
		},
	};
}
async function run(text: string) {
	await emit("input", { text: "owner", source: "interactive" });
	await emit("before_agent_start", { prompt: "owner" });
	await emit("agent_start", {});
	await emit("message_end", assistant(text));
	await emit("agent_settled", {});
}
async function continuation(text: string) {
	await emit("agent_start", {});
	await emit("message_end", assistant(text));
	await emit("agent_settled", {});
}
async function wake(text?: string) {
	const wakeMessage = { role: "custom", customType: "pi-bg-bash", content: "done" };
	await emit("message_start", { message: wakeMessage });
	await emit("agent_start", {});
	await emit("message_end", assistant(text || "Background done."));
	await emit("agent_settled", {});
}
async function aborted(text: string) {
	await emit("input", { text: "owner", source: "interactive" });
	await emit("agent_start", {});
	await emit("message_end", assistant(text, { stopReason: "aborted" }));
	await emit("agent_settled", { aborted: true });
}
const rl = createInterface({ input: process.stdin });
for await (const line of rl) {
	if (!line.trim()) continue;
	const cmd = JSON.parse(line);
	if (cmd.cmd === "session_start") await emit("session_start", {});
	else if (cmd.cmd === "run") await run(cmd.text);
	else if (cmd.cmd === "continuation") await continuation(cmd.text);
	else if (cmd.cmd === "wake") await wake(cmd.text);
	else if (cmd.cmd === "aborted") await aborted(cmd.text);
	else if (cmd.cmd === "input") await emit("input", { text: "answer", source: "interactive" });
	else if (cmd.cmd === "launches") process.stdout.write(`${JSON.stringify({ launches })}\n`);
	else if (cmd.cmd === "tools") {
		process.stdout.write(`${JSON.stringify({ tools: tools.map((tool) => tool.name) })}\n`);
	} else if (cmd.cmd === "state") {
		let state: unknown = null;
		for (let index = entries.length - 1; index >= 0; index--) {
			if (entries[index]?.customType === "lead-notify-state") {
				state = entries[index].data;
				break;
			}
		}
		process.stdout.write(`${JSON.stringify({ state })}\n`);
	}
	process.stdout.write(`OK ${cmd.cmd}\n`);
}
