import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const SKILL_MARKER = "herdr-delegate/SKILL.md";
const CUSTOM_TYPE = "herdr-on-compact";
const ROSTER_HEADER = "herdr-delegate: you are the lead; these agents are still running (name role status pane):";
const IDLE_HEADER = "herdr-delegate: you are the lead (no agents currently running). Keep following the delegation protocol below:";

export interface HerdrOnCompactDeps {
	env?: Record<string, string | undefined>;
	skillDir?: string;
	runHdLs?: (skillDir: string) => string;
	readSkill?: (skillDir: string) => string;
}

function asRecord(value: unknown): Record<string, unknown> | null {
	return value && typeof value === "object" ? (value as Record<string, unknown>) : null;
}

function mentionsSkill(value: unknown): boolean {
	try {
		const text = typeof value === "string" ? value : JSON.stringify(value);
		return typeof text === "string" && text.includes(SKILL_MARKER);
	} catch {
		return false;
	}
}

export function isLeadSession(entries: unknown[]): boolean {
	for (const entry of entries) {
		const item = asRecord(entry);
		if (!item) continue;
		if (item.customType === CUSTOM_TYPE) return true;
		if (item.type === "custom_message") {
			if (mentionsSkill(item.content)) return true;
			continue;
		}
		if (item.type === "toolCall" || item.type === "toolResult") {
			if (mentionsSkill(item)) return true;
			continue;
		}
		const message = asRecord(item.message);
		if (!message) continue;
		const content = Array.isArray(message.content) ? message.content : [];
		for (const block of content) {
			const part = asRecord(block);
			if (!part || (part.type !== "toolCall" && part.type !== "toolResult")) continue;
			if (mentionsSkill(part)) return true;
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

export function createHerdrOnCompactExtension(deps: HerdrOnCompactDeps = {}) {
	return (pi: ExtensionAPI): void => {
		const buildContent = (ctx: ExtensionContext): string | null => {
			try {
				const env = deps.env ?? process.env;
				if (env.HERDR_ENV !== "1") return null;
				const skillDir = deps.skillDir ?? findSkillDir() ?? "";
				const roster = safely(() => (deps.runHdLs ?? defaultRunHdLs)(skillDir), "").trim();
				if (!roster && !isLeadSession(getSessionEntries(ctx))) return null;
				const skill = safely(() => (deps.readSkill ?? defaultReadSkill)(skillDir), "");
				if (!skill.trim()) return roster ? `${ROSTER_HEADER}\n${roster}` : null;
				return roster ? `${ROSTER_HEADER}\n${roster}\n\n${skill}` : `${IDLE_HEADER}\n\n${skill}`;
			} catch {
				return null;
			}
		};

		pi.on("session_compact", (_event, ctx) => {
			try {
				const content = buildContent(ctx);
				if (content) {
					pi.sendMessage({ customType: CUSTOM_TYPE, content, display: false }, { triggerTurn: false });
				}
			} catch {
				return;
			}
		});

		pi.on("turn_end", (event, ctx) => {
			try {
				const outcome = (event as { outcome?: string }).outcome ?? "completed";
				if (outcome !== "completed") return;
				const entries = event.entries ?? [];
				if (!entries.some((entry) => entry?.type === "compaction")) return;
				if (entries.some((entry) => entry?.type === "custom_message" && entry?.customType === CUSTOM_TYPE)) return;
				const content = buildContent(ctx);
				if (!content) return;
				return {
					entries: [...entries, { type: "custom_message", customType: CUSTOM_TYPE, content, display: false }],
				};
			} catch {
				return;
			}
		});
	};
}

export default function (pi: ExtensionAPI) {
	createHerdrOnCompactExtension()(pi);
}
