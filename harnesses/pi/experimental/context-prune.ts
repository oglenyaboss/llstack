import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

interface ProjectedMessage {
	role?: string;
	content?: unknown;
	summary?: string;
	command?: string;
	output?: string;
	excludeFromContext?: boolean;
	sections?: Record<string, unknown>;
	toolsAdded?: unknown;
	stopReason?: string;
	usage?: Record<string, unknown>;
}

interface PendingCheckpoint {
	handoff: string;
	baseOverheadTokens: number;
	estSavedTokens: number;
	estRetainedTokens: number;
	ctxBefore: number;
}

interface ProposedCheckpoint {
	checkpointId: string;
	messageEntryId: string;
	handoff: string;
	appliedAtTurn: number;
	ctxBefore: number;
	estSavedTokens: number;
	estRetainedTokens: number;
}

interface AppliedCheckpoint {
	appliedAtTurn: number;
	ctxBefore: number;
}

interface UsageSnapshot {
	input: number;
	cacheRead: number;
	cacheWrite: number;
	output: number;
	cost: number;
	ctxTokens: number;
	cacheHitPct: number;
}

interface CompactionSettings {
	enabled?: boolean;
	reserveTokens?: number;
	modelOverrides?: Record<string, { reserveTokens?: number; keepRecentTokens?: number }>;
}

export interface ContextPruneDeps {
	logDir?: string;
	now?: () => Date;
}

const DEFAULT_LOG_DIR = join(homedir(), ".pi", "agent", "context-prune-logs");
const DEFAULT_RESERVE_TOKENS = 16_384;
const MIN_SAVED_TOKENS = 50_000;
const MAX_RETAINED_TO_SAVED_RATIO = 0.85;
const MIN_BASE_OVERHEAD_TOKENS = 10_000;
const MAX_BASE_OVERHEAD_TOKENS = 24_000;
const FALLBACK_BASE_OVERHEAD_TOKENS = 12_000;
const HANDOFF_BUFFER_TOKENS = 2_000;
const METER_HIGH_TOKENS = 60_000;
const METER_EVERY_N_RESULTS = 5;
const ESTIMATED_IMAGE_CHARS = 4800;

function asRecord(value: unknown): Record<string, unknown> | null {
	return value && typeof value === "object" ? (value as Record<string, unknown>) : null;
}

function estimateTokens(value: unknown): number {
	if (value == null) return 0;
	if (typeof value === "string") return Math.ceil(value.length / 4);
	if (Array.isArray(value)) {
		let total = 0;
		for (const block of value) {
			if (!block || typeof block !== "object") {
				total += estimateTokens(block);
				continue;
			}
			const b = block as Record<string, unknown>;
			if (b.type === "text" && typeof b.text === "string") {
				total += Math.ceil(b.text.length / 4);
			} else if (b.type === "thinking" && typeof b.thinking === "string") {
				total += Math.ceil(b.thinking.length / 4);
			} else if (b.type === "toolCall") {
				const nameLen = typeof b.name === "string" ? b.name.length : 0;
				const argsStr = b.arguments != null ? JSON.stringify(b.arguments) : "";
				total += Math.ceil((nameLen + argsStr.length) / 4) + 12;
			} else if (b.type === "image") {
				total += 1000;
			} else {
				total += Math.ceil(JSON.stringify(block).length / 4);
			}
		}
		return total;
	}
	return Math.ceil(JSON.stringify(value).length / 4);
}

function estimateTextAndImageChars(value: unknown): number {
	if (typeof value === "string") return value.length;
	if (!Array.isArray(value)) return 0;
	let chars = 0;
	for (const block of value) {
		const b = asRecord(block);
		if (!b) continue;
		if (b.type === "text" && typeof b.text === "string" && b.text) {
			chars += b.text.length;
		} else if (b.type === "image") {
			chars += ESTIMATED_IMAGE_CHARS;
		}
	}
	return chars;
}

function estimateMessageTokens(message: unknown): number {
	const msg = asRecord(message);
	if (!msg) return 0;
	switch (msg.role) {
		case "system": {
			let chars = estimateTextAndImageChars(msg.content);
			const sections = asRecord(msg.sections);
			if (sections) {
				for (const section of Object.values(sections)) {
					if (typeof section === "string") chars += section.length;
				}
			}
			if (msg.toolsAdded) chars += JSON.stringify(msg.toolsAdded).length;
			return Math.ceil(chars / 4);
		}
		case "user":
			return Math.ceil(estimateTextAndImageChars(msg.content) / 4);
		case "assistant": {
			if (typeof msg.content === "string") return Math.ceil(msg.content.length / 4);
			let chars = 0;
			const content = Array.isArray(msg.content) ? msg.content : [];
			for (const block of content) {
				const part = asRecord(block);
				if (!part) continue;
				if (part.type === "text" && typeof part.text === "string") {
					chars += part.text.length;
				} else if (part.type === "thinking" && typeof part.thinking === "string") {
					chars += part.thinking.length;
				} else if (part.type === "toolCall") {
					const args = part.arguments != null ? JSON.stringify(part.arguments) : "";
					chars += (typeof part.name === "string" ? part.name.length : 0) + args.length;
				}
			}
			return Math.ceil(chars / 4);
		}
		case "custom":
		case "toolResult":
			return Math.ceil(estimateTextAndImageChars(msg.content) / 4);
		case "bashExecution":
			if (msg.excludeFromContext) return 0;
			return Math.ceil(
				((typeof msg.command === "string" ? msg.command.length : 0) +
					(typeof msg.output === "string" ? msg.output.length : 0)) /
					4,
			);
		case "branchSummary":
		case "compactionSummary":
			return Math.ceil((typeof msg.summary === "string" ? msg.summary.length : 0) / 4);
		default:
			return 0;
	}
}

function formatK(tokens: number): string {
	if (tokens >= 1000) return `${Math.round(tokens / 1000)}k`;
	return `${tokens}`;
}

function parseUsage(message: unknown): UsageSnapshot | null {
	if (!message || typeof message !== "object") return null;
	const u = (message as { usage?: Record<string, unknown> }).usage;
	if (!u || typeof u !== "object") return null;
	const input = Number(u.input ?? 0) || 0;
	const cacheRead = Number(u.cacheRead ?? 0) || 0;
	const cacheWrite = Number(u.cacheWrite ?? 0) || 0;
	const output = Number(u.output ?? 0) || 0;
	const rawCost = u.cost;
	const cost =
		typeof rawCost === "number"
			? rawCost
			: rawCost && typeof rawCost === "object"
				? Number((rawCost as { total?: unknown }).total ?? 0) || 0
				: 0;
	if (input + cacheRead + cacheWrite + output === 0 && cost === 0) return null;
	const ctxTokens = input + cacheRead + cacheWrite;
	const cacheHitPct = ctxTokens > 0 ? Math.round((cacheRead / ctxTokens) * 1000) / 10 : 0;
	return { input, cacheRead, cacheWrite, output, cost, ctxTokens, cacheHitPct };
}

function estimateProjectedTokens(ctx: ExtensionContext): number {
	const manager = ctx.sessionManager as unknown as {
		buildSessionProjection?: () => {
			entries?: Array<{ messages?: ProjectedMessage[] }>;
		};
	};
	if (typeof manager.buildSessionProjection !== "function") return 0;
	let total = 0;
	try {
		const projection = manager.buildSessionProjection();
		for (const item of projection?.entries ?? []) {
			for (const message of item.messages ?? []) {
				if (message?.role === "system") continue;
				total += estimateMessageTokens(message);
			}
		}
	} catch {
		return 0;
	}
	return total;
}

function contextBeforeTokens(ctx: ExtensionContext, lastUsage: UsageSnapshot | null, projected: number): number {
	return ctx.getContextUsage?.()?.tokens ?? lastUsage?.ctxTokens ?? projected;
}

function compactionSettings(pi: ExtensionAPI): CompactionSettings | undefined {
	try {
		return pi.getSettings?.()?.compaction as CompactionSettings | undefined;
	} catch {
		return undefined;
	}
}

function compactionCeiling(pi: ExtensionAPI, ctx: ExtensionContext, ctxWin: number | null): { ceiling: number | null; enabled: boolean } {
	const settings = compactionSettings(pi);
	if (settings?.enabled === false) return { ceiling: ctxWin, enabled: false };
	if (ctxWin == null) return { ceiling: null, enabled: true };
	const model = ctx.model as { id?: string; provider?: string } | undefined;
	const provider = typeof model?.provider === "string" ? model.provider : "";
	const id = typeof model?.id === "string" ? model.id : "";
	const modelKey = provider && id ? `${provider}/${id}` : "";
	const override = modelKey ? settings?.modelOverrides?.[modelKey] : undefined;
	const reserve = override?.reserveTokens ?? settings?.reserveTokens ?? DEFAULT_RESERVE_TOKENS;
	return { ceiling: Math.max(1, ctxWin - reserve), enabled: true };
}

export function createContextPruneExtension(deps: ContextPruneDeps = {}) {
	return (pi: ExtensionAPI): void => {
		const logDir = deps.logDir ?? DEFAULT_LOG_DIR;
		const now = deps.now ?? (() => new Date());
		let sessionId = "unknown";
		let turnCounter = 0;
		let checkpointSeq = 0;
		let cumCost = 0;
		let lastUsage: UsageSnapshot | null = null;
		let pendingCheckpoint: PendingCheckpoint | null = null;
		let proposedCheckpoint: ProposedCheckpoint | null = null;
		let lastApplied: AppliedCheckpoint | null = null;
		let logDirReady = false;
		let toolResultsSinceMeter = 0;
		let lastMeterBand: number | null = null;

		function writeLog(eventType: string, payload: Record<string, unknown>): void {
			try {
				if (!logDirReady) {
					mkdirSync(logDir, { recursive: true });
					logDirReady = true;
				}
				const safeId = sessionId.replace(/[^a-zA-Z0-9._-]/g, "_") || "unknown";
				const record = { ts: now().toISOString(), sessionId, event: eventType, ...payload };
				appendFileSync(join(logDir, `${safeId}.jsonl`), `${JSON.stringify(record)}\n`, "utf8");
			} catch {
				return;
			}
		}

		function restoreSessionCounters(ctx: ExtensionContext): { turns: number; cost: number; usage: UsageSnapshot | null } {
			const manager = ctx.sessionManager as unknown as {
				getBranch?: () => Array<{ type?: string; message?: ProjectedMessage }>;
				getEntries?: () => Array<{ type?: string; message?: ProjectedMessage }>;
			};
			let entries: Array<{ type?: string; message?: ProjectedMessage }> = [];
			try {
				if (typeof manager.getBranch === "function") entries = manager.getBranch() ?? [];
				else if (typeof manager.getEntries === "function") entries = manager.getEntries() ?? [];
			} catch {
				return { turns: 0, cost: 0, usage: null };
			}
			let turns = 0;
			let cost = 0;
			let latestUsage: UsageSnapshot | null = null;
			for (const entry of entries) {
				if (entry?.type !== "message") continue;
				const msg = entry.message;
				if (msg?.role !== "assistant") continue;
				turns += 1;
				if (msg.stopReason === "error" || msg.stopReason === "aborted") continue;
				const snap = parseUsage(msg);
				if (snap) {
					cost += snap.cost;
					latestUsage = snap;
				}
			}
			return { turns, cost, usage: latestUsage };
		}

		function resetMeter(): void {
			toolResultsSinceMeter = 0;
			lastMeterBand = null;
		}

		function reconcileProposedCheckpoint(ctx: ExtensionContext, mode: "check" | "finalize"): void {
			const proposed = proposedCheckpoint;
			if (!proposed) return;
			let branch: unknown[] = [];
			try {
				const manager = ctx.sessionManager as unknown as { getBranch?: () => unknown[] };
				if (typeof manager.getBranch === "function") branch = manager.getBranch() ?? [];
			} catch {
				branch = [];
			}
			const committed = branch.some((entry) => {
				const record = asRecord(entry);
				return record?.type === "compaction" && asRecord(record.details)?.checkpointId === proposed.checkpointId;
			});
			if (!committed) {
				if (mode === "finalize") {
					proposedCheckpoint = null;
					writeLog("checkpoint_skipped", {
						turnIndex: turnCounter,
						checkpointId: proposed.checkpointId,
						reason: "uncommitted_at_turn_end",
						ctxBefore: proposed.ctxBefore,
					});
				}
				return;
			}
			proposedCheckpoint = null;
			lastApplied = { appliedAtTurn: proposed.appliedAtTurn, ctxBefore: proposed.ctxBefore };
			writeLog("checkpoint_applied", {
				turnIndex: proposed.appliedAtTurn,
				model: ctx.model?.id ?? null,
				checkpointId: proposed.checkpointId,
				messageEntryId: proposed.messageEntryId,
				ctxBefore: proposed.ctxBefore,
				estRetainedTokens: proposed.estRetainedTokens,
				estSavedTokens: proposed.estSavedTokens,
				handoff: proposed.handoff,
			});
			resetMeter();
		}

		function resetSessionState(ctx: ExtensionContext, reason: string): void {
			const nextSessionId = ctx.sessionManager.getSessionId?.() || `session-${Date.now()}`;
			const sameSessionResume = reason === "resume" && nextSessionId === sessionId;
			sessionId = nextSessionId;
			if (!sameSessionResume) {
				const restored = restoreSessionCounters(ctx);
				turnCounter = restored.turns;
				cumCost = restored.cost;
				lastUsage = restored.usage;
			}
			pendingCheckpoint = null;
			proposedCheckpoint = null;
			lastApplied = null;
			resetMeter();
			writeLog("session_init", {
				reason,
				cwd: ctx.sessionManager.getCwd?.() ?? null,
				sessionFile: ctx.sessionManager.getSessionFile?.() ?? null,
				model: ctx.model?.id ?? null,
				restoredTurns: turnCounter,
				restoredCost: Math.round(cumCost * 10000) / 10000,
			});
		}

		pi.on("session_start", (event, ctx) => {
			resetSessionState(ctx, (event as { reason?: string }).reason ?? "session_start");
		});

		pi.on("session_tree", (_event, ctx) => {
			if (pendingCheckpoint) {
				writeLog("checkpoint_discarded", {
					turnIndex: turnCounter,
					reason: "session_tree",
					handoff: pendingCheckpoint.handoff,
				});
			}
			const restored = restoreSessionCounters(ctx);
			turnCounter = restored.turns;
			cumCost = restored.cost;
			lastUsage = restored.usage;
			pendingCheckpoint = null;
			proposedCheckpoint = null;
			lastApplied = null;
			resetMeter();
			writeLog("session_tree", {
				turnIndex: turnCounter,
				leafId: ctx.sessionManager.getLeafId?.() ?? null,
				model: ctx.model?.id ?? null,
				restoredTurns: turnCounter,
				restoredCost: Math.round(cumCost * 10000) / 10000,
			});
		});

		pi.on("session_shutdown", (event, ctx) => {
			reconcileProposedCheckpoint(ctx, "finalize");
			writeLog("session_shutdown", {
				turns: turnCounter,
				cumCost: Math.round(cumCost * 10000) / 10000,
				pendingUnapplied: pendingCheckpoint ? 1 : 0,
			});
			pendingCheckpoint = null;
			proposedCheckpoint = null;
			lastApplied = null;
		});

		pi.on("session_compact", (event, ctx) => {
			if (pendingCheckpoint) {
				writeLog("checkpoint_discarded", {
					turnIndex: turnCounter,
					reason: "native_compaction",
					handoff: pendingCheckpoint.handoff,
				});
			}
			pendingCheckpoint = null;
			proposedCheckpoint = null;
			lastApplied = null;
			resetMeter();
			writeLog("native_compaction", {
				turnIndex: turnCounter,
				model: ctx.model?.id ?? null,
				fromExtension: (event as { fromExtension?: boolean }).fromExtension ?? false,
				tokensBefore: (event as { compactionEntry?: { tokensBefore?: number } }).compactionEntry?.tokensBefore ?? null,
			});
		});

		pi.on("message_end", (event, ctx) => {
			const msg = event.message as ProjectedMessage | undefined;
			reconcileProposedCheckpoint(ctx, msg?.role === "assistant" ? "finalize" : "check");
			if (msg?.role !== "assistant") return;
			if (msg.stopReason === "error" || msg.stopReason === "aborted") return;
			const snap = parseUsage(msg);
			if (!snap) return;
			lastUsage = snap;
			cumCost += snap.cost;
			if (lastApplied) {
				const applied = lastApplied;
				lastApplied = null;
				writeLog("post_checkpoint_turn", {
					turnIndex: turnCounter + 1,
					appliedAtTurn: applied.appliedAtTurn,
					ctxBefore: applied.ctxBefore,
					ctxAfter: snap.ctxTokens,
					actualCtxDelta: snap.ctxTokens - applied.ctxBefore,
					input: snap.input,
					cacheRead: snap.cacheRead,
					cacheWrite: snap.cacheWrite,
					cacheHitPct: snap.cacheHitPct,
					turnCost: Math.round(snap.cost * 100000) / 100000,
				});
			}
		});

		pi.registerTool({
			name: "context_checkpoint",
			label: "Context Checkpoint",
			executionMode: "sequential",
			description:
				"Replace everything before the current turn with a structured handoff via a native compaction entry at turn end. Raw history stays on disk. Call context_checkpoint as the only tool in its turn. Use on a clean phase boundary (merged PR, completed research/discovery, topic switch) once the [ctx: ...] meter appears, older raw context is no longer needed, and more than ~5–10 turns of work remain — a single cold turn pays back in roughly 5–10 cached turns, so do not wait for compact limit pressure; do not call on small contexts, mid-phase, with only a few turns left, or right after a recent checkpoint. Before calling, pack the current goal and binding constraints, completed work (PRs, SHAs, branches), open or parallel lanes (one line per lane with agent, worktree, PR, brief and payload paths, and the next step), and active skill paths into handoff. Active parallel workers or agents do NOT block a wave-boundary checkpoint as long as each open lane's agent, worktree, PR, brief/payload path, and next step are captured in handoff; defer the call only if a live parallel task still depends on unrecorded raw output from earlier turns.",
			promptSnippet: "Checkpoint the earlier conversation into a structured handoff with a native compaction at turn end",
			promptGuidelines: [
				"Call context_checkpoint for ROI on a clean phase boundary (merged PR, completed research/discovery, topic switch) once the [ctx: ...] meter appears, older raw context is no longer needed, and more than ~5–10 turns of work remain — do not wait for compact limit pressure; do not call on small contexts, mid-phase or mid-discussion, when only a few turns remain, and never again right after a checkpoint was already queued or applied.",
				"Before calling context_checkpoint, write handoff as a structured handoff that carries the current goal and binding constraints, completed work (PRs/SHAs/branches), every open or parallel lane on one line with agent/worktree/PR/brief and payload paths/next step, and the active skill paths needed to continue.",
				"Active parallel workers or agents do NOT block a wave-boundary checkpoint as long as each open lane's agent, worktree, PR, brief/payload path, and next step are captured in handoff. Defer context_checkpoint only if a live parallel task still depends on unrecorded raw output from earlier turns; raw history stays on disk and can still be read from files.",
			],
			parameters: {
				type: "object",
				required: ["handoff"],
				properties: {
					handoff: {
						type: "string",
						description:
							"Structured handoff replacing everything before the current turn: current goal and binding constraints, completed work (PRs/SHAs/branches), one line per open or parallel lane with agent/worktree/PR/brief and payload paths/next step, and active skill paths.",
					},
				},
			},
			async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
				const raw = (params as { handoff?: unknown }).handoff;
				const handoff = typeof raw === "string" ? raw.trim() : "";
				if (!handoff) {
					writeLog("checkpoint_rejected", { turnIndex: turnCounter, reason: "empty_handoff" });
					return {
						content: [{ type: "text", text: "Error: handoff must not be empty." }],
						details: { ok: false, reason: "empty_handoff" },
						isError: true,
					};
				}
				if (pendingCheckpoint) {
					writeLog("checkpoint_rejected", { turnIndex: turnCounter, reason: "already_queued" });
					return {
						content: [{ type: "text", text: "Error: a checkpoint is already queued for this turn." }],
						details: { ok: false, reason: "already_queued" },
						isError: true,
					};
				}

				const projected = estimateProjectedTokens(ctx);
				const ctxBefore = contextBeforeTokens(ctx, lastUsage, projected);
				const baseOverheadTokens =
					ctxBefore > projected
						? Math.min(MAX_BASE_OVERHEAD_TOKENS, Math.max(MIN_BASE_OVERHEAD_TOKENS, ctxBefore - projected))
						: FALLBACK_BASE_OVERHEAD_TOKENS;
				const handoffTokens = estimateTokens(handoff);
				const estRetainedTokens = baseOverheadTokens + handoffTokens + HANDOFF_BUFFER_TOKENS;
				const estSavedTokens = Math.max(0, ctxBefore - estRetainedTokens);
				if (estSavedTokens < MIN_SAVED_TOKENS || estRetainedTokens > estSavedTokens * MAX_RETAINED_TO_SAVED_RATIO) {
					writeLog("checkpoint_rejected", {
						turnIndex: turnCounter,
						reason: "low_roi_checkpoint",
						ctxBefore,
						projectedContentTokens: projected,
						estRetainedTokens,
						estSavedTokens,
					});
					return {
						content: [
							{
								type: "text",
								text: `Error: checkpoint has poor ROI (retain ~${formatK(estRetainedTokens)} tok, save ~${formatK(estSavedTokens)} tok). Shorten the handoff or defer the checkpoint until more context has accumulated.`,
							},
						],
						details: { ok: false, reason: "low_roi_checkpoint", ctxBefore, estRetainedTokens, estSavedTokens },
						isError: true,
					};
				}

				pendingCheckpoint = {
					handoff,
					baseOverheadTokens,
					estSavedTokens,
					estRetainedTokens,
					ctxBefore,
				};
				writeLog("checkpoint_queued", {
					turnIndex: turnCounter,
					model: ctx.model?.id ?? null,
					ctxBefore,
					estRetainedTokens,
					estSavedTokens,
					handoff,
				});
				return {
					content: [
						{
							type: "text",
							text: `Queued checkpoint replacing everything before this turn: ~${formatK(estRetainedTokens)} retained, ~${formatK(estSavedTokens)} saved. The native compaction entry is emitted at turn end; raw history stays on disk. Do not call context_checkpoint again on the next turn.`,
						},
					],
					details: { ok: true, ctxBefore, estRetainedTokens, estSavedTokens },
				};
			},
		});

		pi.on("tool_result", (event, ctx) => {
			reconcileProposedCheckpoint(ctx, "check");
			if ((event as { parentToolCallId?: string }).parentToolCallId) return;
			if (!Array.isArray(event.content) || event.content.length === 0) return;

			const usage = ctx.getContextUsage?.();
			const ctxTok = usage?.tokens ?? lastUsage?.ctxTokens ?? null;
			if (ctxTok == null) return;
			const ctxWin = usage?.contextWindow ?? null;
			const { ceiling, enabled } = compactionCeiling(pi, ctx, ctxWin);
			const pct = ceiling != null && ceiling > 0 ? Math.round((ctxTok / ceiling) * 100) : null;
			const toolName = (event as { toolName?: string }).toolName;
			const alwaysShow = toolName === "context_checkpoint";
			toolResultsSinceMeter += 1;
			const band = pct == null ? null : Math.floor(pct / 10);
			const crossedBand = band !== null && band !== lastMeterBand;
			if (!alwaysShow) {
				const highEnough = ctxTok >= METER_HIGH_TOKENS;
				if (!highEnough || (!crossedBand && toolResultsSinceMeter < METER_EVERY_N_RESULTS)) return;
			}

			const ctxPart =
				ceiling != null && pct != null
					? `${formatK(ctxTok)}/${formatK(ceiling)} (${pct}%${enabled ? " of compact limit" : ""})`
					: formatK(ctxTok);
			const cachePart = lastUsage ? ` | cache: ${lastUsage.cacheHitPct}%` : "";
			const costPart = cumCost > 0 ? ` | $${cumCost.toFixed(2)}` : "";
			const meter = `\n[ctx: ${ctxPart}${cachePart}${costPart}]`;

			const nextContent = [...event.content];
			let appended = false;
			for (let i = nextContent.length - 1; i >= 0; i--) {
				const block = nextContent[i];
				if (block && typeof block === "object" && (block as { type?: string }).type === "text") {
					const textBlock = block as { type: "text"; text: string };
					nextContent[i] = { ...textBlock, text: `${textBlock.text}${meter}` };
					appended = true;
					break;
				}
			}
			if (!appended) nextContent.push({ type: "text", text: meter.trimStart() });

			resetMeter();
			lastMeterBand = band;
			const patch: Record<string, unknown> = { content: nextContent };
			const structured = (event as { structuredContent?: unknown }).structuredContent;
			if (structured !== undefined) patch.structuredContent = structured;
			return patch;
		});

		pi.on("turn_end", (event, ctx) => {
			reconcileProposedCheckpoint(ctx, "finalize");
			turnCounter += 1;
			const outcome = (event as { outcome?: string }).outcome ?? "completed";
			const snap = outcome === "completed" ? parseUsage(event.message) : null;
			const ctxUsage = ctx.getContextUsage?.();
			const { ceiling } = compactionCeiling(pi, ctx, ctxUsage?.contextWindow ?? null);

			writeLog("turn_metrics", {
				turnIndex: turnCounter,
				outcome,
				model: ctx.model?.id ?? null,
				ctxTokens: snap?.ctxTokens ?? null,
				reportedCtxTokens: ctxUsage?.tokens ?? null,
				ctxWindow: ctxUsage?.contextWindow ?? null,
				effectiveCeiling: ceiling,
				input: snap?.input ?? null,
				cacheRead: snap?.cacheRead ?? null,
				cacheWrite: snap?.cacheWrite ?? null,
				output: snap?.output ?? null,
				turnCost: snap ? Math.round(snap.cost * 100000) / 100000 : null,
				cumCost: Math.round(cumCost * 10000) / 10000,
				cacheHitPct: snap?.cacheHitPct ?? null,
				pendingCheckpoint: pendingCheckpoint ? 1 : 0,
			});

			if (lastApplied && outcome === "completed") {
				const applied = lastApplied;
				lastApplied = null;
				const ctxAfter = snap?.ctxTokens ?? ctxUsage?.tokens ?? null;
				writeLog("post_checkpoint_turn", {
					turnIndex: turnCounter,
					appliedAtTurn: applied.appliedAtTurn,
					ctxBefore: applied.ctxBefore,
					ctxAfter,
					actualCtxDelta: ctxAfter != null ? ctxAfter - applied.ctxBefore : null,
					input: snap?.input ?? null,
					cacheRead: snap?.cacheRead ?? null,
					cacheWrite: snap?.cacheWrite ?? null,
					cacheHitPct: snap?.cacheHitPct ?? null,
					turnCost: snap ? Math.round(snap.cost * 100000) / 100000 : null,
				});
			}

			const queued = pendingCheckpoint;
			if (!queued) return;
			pendingCheckpoint = null;

			const stopReason = (event.message as { stopReason?: string } | undefined)?.stopReason;
			if (outcome !== "completed" || stopReason === "length" || stopReason === "error" || stopReason === "aborted") {
				writeLog("checkpoint_discarded", {
					turnIndex: turnCounter,
					reason: stopReason === "length" || stopReason === "error" || stopReason === "aborted" ? `stop_reason_${stopReason}` : `turn_outcome_${outcome}`,
					handoff: queued.handoff,
				});
				return;
			}

			const priorEntries = [...(event.entries ?? [])];
			if (priorEntries.some((entry) => entry.type === "compaction")) {
				writeLog("checkpoint_skipped", {
					turnIndex: turnCounter,
					reason: "prior_compaction_in_turn_end",
					handoff: queued.handoff,
				});
				return;
			}

			const messageEntryId = event.messageEntryId;
			if (typeof messageEntryId !== "string" || messageEntryId.length === 0) {
				writeLog("checkpoint_skipped", {
					turnIndex: turnCounter,
					reason: "missing_message_entry_id",
					handoff: queued.handoff,
				});
				return;
			}

			const toolResults = Array.isArray(event.toolResults) ? event.toolResults : [];
			const toolResultEntryIds = event.toolResultEntryIds ?? [];
			const content = event.message?.role === "assistant" && Array.isArray(event.message.content) ? event.message.content : [];
			const calls = content.filter((block) => block.type === "toolCall");
			const editedCurrentTurn = priorEntries.some(
				(entry) => entry.type === "context_edit" && (entry.targetId === messageEntryId || toolResultEntryIds.includes(entry.targetId)),
			);
			const standalone =
				!editedCurrentTurn &&
				!priorEntries.some((entry) => entry.type === "custom_message") &&
				calls.length === 1 &&
				calls[0].name === "context_checkpoint" &&
				toolResults.length === 1 &&
				toolResults[0]?.toolCallId === calls[0].id;
			let summary = queued.handoff;
			let firstKeptEntryId: string | null = messageEntryId;
			if (standalone) {
				const visibleText = content
					.filter((block) => block.type === "text")
					.map((block) => block.text.trim())
					.filter((text) => text && !queued.handoff.includes(text))
					.join("\n");
				if (visibleText && !queued.handoff.includes(visibleText)) summary = `${queued.handoff}\n\n${visibleText}`;
				firstKeptEntryId = null;
			}
			let keptTurnTokens = 0;
			if (!standalone) {
				const contextEntries = event.context?.contextEntries ?? [];
				const anchorIndex = contextEntries.findIndex((entry) => entry.sourceEntry.id === messageEntryId);
				if (anchorIndex >= 0) {
					keptTurnTokens = contextEntries.slice(anchorIndex).reduce(
						(total, entry) => total + entry.messages.reduce((sum, message) => sum + estimateMessageTokens(message), 0),
						0,
					);
				} else {
					keptTurnTokens =
						estimateMessageTokens(event.message) +
						toolResults.reduce((total, result) => total + estimateMessageTokens(result), 0) +
						priorEntries
							.filter((entry) => entry.type === "custom_message")
							.reduce((total, entry) => total + estimateMessageTokens({ role: "custom", content: entry.content }), 0);
				}
			}
			let estRetainedTokens = queued.estRetainedTokens;
			let estSavedTokens = queued.estSavedTokens;
			if (standalone || keptTurnTokens > 0) {
				const actualRetained = queued.baseOverheadTokens + estimateTokens(summary) + keptTurnTokens;
				const actualSaved = Math.max(0, queued.ctxBefore - actualRetained);
				if (actualSaved < MIN_SAVED_TOKENS || actualRetained > actualSaved * MAX_RETAINED_TO_SAVED_RATIO) {
					writeLog("checkpoint_skipped", {
						turnIndex: turnCounter,
						reason: "low_roi_at_turn_end",
						handoff: queued.handoff,
						keptTurnTokens,
						actualRetainedTokens: actualRetained,
						actualSavedTokens: actualSaved,
					});
					return;
				}
				estRetainedTokens = actualRetained;
				estSavedTokens = actualSaved;
			}

			const checkpointId = `checkpoint-${sessionId}-${turnCounter}-${++checkpointSeq}`;
			proposedCheckpoint = {
				checkpointId,
				messageEntryId,
				handoff: queued.handoff,
				appliedAtTurn: turnCounter,
				ctxBefore: queued.ctxBefore,
				estSavedTokens,
				estRetainedTokens,
			};
			return {
				entries: [
					...priorEntries,
					{
						type: "compaction",
						summary,
						firstKeptEntryId,
						details: {
							source: "context-prune",
							checkpointId,
							estSavedTokens,
							estRetainedTokens,
							ctxBefore: queued.ctxBefore,
						},
					},
				],
			};
		});
	};
}

export default function (pi: ExtensionAPI) {
	createContextPruneExtension()(pi);
}
