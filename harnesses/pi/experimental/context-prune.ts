import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

interface ProjectedMessage {
	role?: string;
	content?: unknown;
	toolName?: string;
	toolCallId?: string;
	stopReason?: string;
}

interface ProjectedItem {
	sourceEntry: {
		id: string;
		type: string;
		message?: ProjectedMessage;
		customType?: string;
	};
	messages: ProjectedMessage[];
	editable: boolean;
}

interface PendingCompression {
	fromId: string;
	toId: string;
	summary: string;
	resolvedFromId: string;
	resolvedToId: string;
	headId: string;
	targetIds: string[];
	estTokensBefore: number;
	estTokensSummary: number;
	estTokensSaved: number;
}

interface AppliedCompressionBatch {
	appliedAtTurn: number;
	ranges: Array<{ fromId: string; toId: string; targetCount: number; estTokensSaved: number }>;
	totalTargetCount: number;
	totalEstTokensSaved: number;
	ctxBefore: number | null;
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

const LOG_DIR = join(homedir(), ".pi", "agent", "context-prune-logs");
const MAX_PREVIEW_CHARS = 90;

function estimateTokens(value: unknown): number {
	if (value == null) return 0;
	const text = typeof value === "string" ? value : JSON.stringify(value);
	return Math.ceil(text.length / 4);
}

function extractPreview(content: unknown): string {
	let raw = "";
	if (typeof content === "string") {
		raw = content;
	} else if (Array.isArray(content)) {
		const parts: string[] = [];
		for (const block of content) {
			if (!block || typeof block !== "object") continue;
			const b = block as Record<string, unknown>;
			if (b.type === "text" && typeof b.text === "string") {
				parts.push(b.text);
			} else if (b.type === "toolCall" && typeof b.name === "string") {
				parts.push(`[call:${b.name}]`);
			} else if (b.type === "image") {
				parts.push("[image]");
			}
		}
		raw = parts.join(" ");
	}
	const singleLine = raw.replace(/\s+/g, " ").trim();
	if (singleLine.length <= MAX_PREVIEW_CHARS) return singleLine;
	return `${singleLine.slice(0, MAX_PREVIEW_CHARS - 1)}…`;
}

function getToolCallIds(msg: ProjectedMessage | undefined): string[] {
	if (!msg || !Array.isArray(msg.content)) return [];
	const ids: string[] = [];
	for (const block of msg.content) {
		if (!block || typeof block !== "object") continue;
		const b = block as Record<string, unknown>;
		if (b.type === "toolCall" && typeof b.id === "string") {
			ids.push(b.id);
		}
	}
	return ids;
}

function isEditableEntry(sourceEntry: ProjectedItem["sourceEntry"], msg: ProjectedMessage | undefined): boolean {
	if (sourceEntry.type === "custom_message") return true;
	if (sourceEntry.type !== "message") return false;
	const role = msg?.role ?? sourceEntry.message?.role;
	return role === "user" || role === "assistant" || role === "toolResult";
}

function getProjectedEntries(ctx: ExtensionContext): ProjectedItem[] {
	const sm = ctx.sessionManager as unknown as {
		buildSessionProjection?: () => {
			entries: Array<{ sourceEntry: ProjectedItem["sourceEntry"]; messages: ProjectedMessage[] }>;
		};
	};
	if (typeof sm.buildSessionProjection !== "function") return [];
	const projection = sm.buildSessionProjection();
	const raw = (projection.entries ?? []).filter((item) => item.messages && item.messages.length > 0);

	// Collect all toolResult.toolCallIds present in projection so we can exclude the in-flight assistant turn.
	const resolvedResultIds = new Set<string>();
	for (const item of raw) {
		const msg = item.messages[0];
		if (msg?.role === "toolResult" && typeof msg.toolCallId === "string") {
			resolvedResultIds.add(msg.toolCallId);
		}
	}

	const items: ProjectedItem[] = [];
	for (let i = 0; i < raw.length; i++) {
		const item = raw[i];
		const msg = item.messages[0];
		if ((msg?.role ?? item.sourceEntry.message?.role) === "system") continue;
		const isTrailingInFlightAssistant =
			i === raw.length - 1 &&
			msg?.role === "assistant" &&
			getToolCallIds(msg).some((id) => !resolvedResultIds.has(id));
		if (isTrailingInFlightAssistant) continue;
		items.push({
			sourceEntry: item.sourceEntry,
			messages: item.messages,
			editable: isEditableEntry(item.sourceEntry, msg),
		});
	}
	return items;
}

function resolveSpanBounds(
	entries: ProjectedItem[],
	fromIdx: number,
	toIdx: number,
): { start: number; end: number } {
	let start = fromIdx;
	let end = toIdx;

	let changed = true;
	while (changed) {
		changed = false;

		const callIds = new Set<string>();
		for (let i = start; i <= end; i++) {
			for (const id of getToolCallIds(entries[i].messages[0])) {
				callIds.add(id);
			}
		}
		if (callIds.size > 0) {
			for (let i = end + 1; i < entries.length; i++) {
				const msg = entries[i].messages[0];
				if (msg?.role === "toolResult" && typeof msg.toolCallId === "string" && callIds.has(msg.toolCallId)) {
					end = i;
					changed = true;
				}
			}
		}

		const resultCallIds = new Set<string>();
		for (let i = start; i <= end; i++) {
			const msg = entries[i].messages[0];
			if (msg?.role === "toolResult" && typeof msg.toolCallId === "string") {
				resultCallIds.add(msg.toolCallId);
			}
		}
		if (resultCallIds.size > 0) {
			for (let i = start - 1; i >= 0; i--) {
				const ids = getToolCallIds(entries[i].messages[0]);
				if (ids.some((id) => resultCallIds.has(id))) {
					start = i;
					changed = true;
				}
			}
		}
	}

	return { start, end };
}

function isValidHeadCandidate(item: ProjectedItem): boolean {
	if (!item.editable) return false;
	const msg = item.messages[0];
	const role = msg?.role ?? item.sourceEntry.message?.role;
	if (role === "toolResult") return false;
	if (role === "assistant") {
		const stop = msg?.stopReason ?? item.sourceEntry.message?.stopReason;
		if (stop === "error" || stop === "aborted") return false;
	}
	return true;
}

function effectiveRole(item: ProjectedItem | undefined): string | null {
	if (!item) return null;
	if (item.sourceEntry.type === "custom_message") return "user";
	return item.messages[0]?.role ?? item.sourceEntry.message?.role ?? null;
}

function pickHeadEntry(
	entries: ProjectedItem[],
	start: number,
	end: number,
): ProjectedItem | null {
	const slice = entries.slice(start, end + 1);
	const candidates = slice.filter(isValidHeadCandidate);
	if (candidates.length === 0) return null;

	const prevRole = effectiveRole(entries[start - 1]);
	const nextRole = effectiveRole(entries[end + 1]);

	const alternating = candidates.find((c) => {
		const r = effectiveRole(c);
		return r !== prevRole && r !== nextRole;
	});
	if (alternating) return alternating;

	// Prefer assistant summary over user-authored replacement if alternation is already constrained.
	const assistantCandidate = candidates.find((c) => effectiveRole(c) === "assistant");
	return assistantCandidate ?? candidates[0];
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
	if (input + cacheRead + cacheWrite + output === 0) return null;
	const rawCost = u.cost;
	const cost =
		typeof rawCost === "number"
			? rawCost
			: rawCost && typeof rawCost === "object"
				? Number((rawCost as { total?: unknown }).total ?? 0) || 0
				: 0;
	const ctxTokens = input + cacheRead + cacheWrite;
	const cacheHitPct = ctxTokens > 0 ? Math.round((cacheRead / ctxTokens) * 1000) / 10 : 0;
	return { input, cacheRead, cacheWrite, output, cost, ctxTokens, cacheHitPct };
}

export default function (pi: ExtensionAPI) {
	let sessionId = "unknown";
	let turnCounter = 0;
	let cumCost = 0;
	let lastUsage: UsageSnapshot | null = null;
	let pendingCompressions: PendingCompression[] = [];
	let lastApplied: AppliedCompressionBatch | null = null;
	let logDirReady = false;

	function writeLog(eventType: string, payload: Record<string, unknown>): void {
		try {
			if (!logDirReady) {
				mkdirSync(LOG_DIR, { recursive: true });
				logDirReady = true;
			}
			const safeId = sessionId.replace(/[^a-zA-Z0-9._-]/g, "_") || "unknown";
			const record = {
				ts: new Date().toISOString(),
				sessionId,
				event: eventType,
				...payload,
			};
			appendFileSync(join(LOG_DIR, `${safeId}.jsonl`), `${JSON.stringify(record)}\n`, "utf8");
		} catch {
			// Logging must never break agent execution.
		}
	}

	function resetSessionState(ctx: ExtensionContext, reason: string): void {
		sessionId = ctx.sessionManager.getSessionId?.() || `session-${Date.now()}`;
		turnCounter = 0;
		cumCost = 0;
		lastUsage = null;
		pendingCompressions = [];
		lastApplied = null;
		writeLog("session_init", {
			reason,
			cwd: ctx.sessionManager.getCwd?.() ?? null,
			sessionFile: ctx.sessionManager.getSessionFile?.() ?? null,
			model: ctx.model?.id ?? null,
		});
	}

	pi.on("session_start", (event, ctx) => {
		const reason = (event as { reason?: string }).reason ?? "session_start";
		resetSessionState(ctx, reason);
	});

	pi.on("session_tree", (_event, ctx) => {
		lastUsage = null;
		pendingCompressions = [];
		lastApplied = null;
		writeLog("session_tree", {
			turnIndex: turnCounter,
			leafId: ctx.sessionManager.getLeafId?.() ?? null,
			model: ctx.model?.id ?? null,
		});
	});

	pi.on("session_shutdown", () => {
		writeLog("session_shutdown", {
			turns: turnCounter,
			cumCost: Math.round(cumCost * 10000) / 10000,
			pendingUnapplied: pendingCompressions.length,
		});
		pendingCompressions = [];
		lastApplied = null;
	});

	pi.on("session_compact", (event, ctx) => {
		pendingCompressions = [];
		lastApplied = null;
		writeLog("native_compaction", {
			turnIndex: turnCounter,
			model: ctx.model?.id ?? null,
			fromExtension: (event as { fromExtension?: boolean }).fromExtension ?? false,
			tokensBefore: (event as { compactionEntry?: { tokensBefore?: number } }).compactionEntry?.tokensBefore ?? null,
		});
	});

	pi.on("message_end", (event) => {
		const msg = event.message as { role?: string; stopReason?: string } | undefined;
		if (msg?.role !== "assistant") return;
		if (msg.stopReason === "error" || msg.stopReason === "aborted") return;
		const snap = parseUsage(msg);
		if (!snap) return;
		lastUsage = snap;
		cumCost += snap.cost;
	});

	pi.registerTool({
		name: "context_map",
		label: "Context Map",
		description:
			"Inspect the current visible conversation context as a compact list of entry IDs, roles, estimated token sizes, and previews so you can decide which completed spans to compress with context_compress.",
		promptSnippet: "Inspect visible context entries and token sizes before compressing completed spans",
		promptGuidelines: [
			"Use context_map and context_compress when a completed subtask or stale exploration is bloating context; prefer compressing closed task spans into concise summaries rather than mid-task snippets.",
		],
		parameters: Type.Object({}),
		async execute(_toolCallId, _params, _signal, _onUpdate, ctx) {
			const entries = getProjectedEntries(ctx);
			const usage = ctx.getContextUsage?.();
			let totalEst = 0;
			const lines: string[] = [];

			for (let i = 0; i < entries.length; i++) {
				const item = entries[i];
				const msg = item.messages[0];
				const id = item.sourceEntry.id;
				const role = msg?.role ?? item.sourceEntry.type;
				const toolTag = role === "toolResult" && msg?.toolName ? `:${msg.toolName}` : "";
				const lockTag = item.editable ? "" : " [non-editable]";
				const est = estimateTokens(msg?.content);
				totalEst += est;
				const preview = extractPreview(msg?.content);
				lines.push(`${String(i + 1).padStart(3, " ")}. [${id}] ${role}${toolTag}${lockTag} (~${formatK(est)} tok): ${preview}`);
			}

			const header = `Visible entries: ${entries.length} | est content: ~${formatK(totalEst)} tok | reported ctx: ${usage?.tokens != null ? formatK(usage.tokens) : "n/a"}${usage?.contextWindow ? `/${formatK(usage.contextWindow)}` : ""}`;
			const text = `${header}\n${lines.join("\n")}`;

			writeLog("map_called", {
				turnIndex: turnCounter,
				model: ctx.model?.id ?? null,
				reportedCtxTokens: usage?.tokens ?? null,
				estTotalTokens: totalEst,
				entryCount: entries.length,
				mapText: text,
			});

			return {
				content: [{ type: "text", text }],
				details: { entryCount: entries.length, estTotalTokens: totalEst },
			};
		},
	});

	pi.registerTool({
		name: "context_compress",
		label: "Context Compress",
		executionMode: "sequential",
		description:
			"Compress a completed contiguous range of visible context entries [fromId..toId] into a concise summary. Applied at turn end without modifying raw session history on disk.",
		promptSnippet: "Compress a completed range of context entries into a concise summary",
		parameters: Type.Object({
			fromId: Type.String({ description: "Starting entry ID from context_map" }),
			toId: Type.String({ description: "Ending entry ID from context_map (inclusive)" }),
			summary: Type.String({
				description:
					"Concise summary replacing the span: decisions made, files/commits changed, verified facts, and any open threads still needed.",
			}),
		}),
		async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
			const summary = params.summary.trim();
			if (!summary) {
				writeLog("compress_rejected", {
					turnIndex: turnCounter,
					reason: "empty_summary",
					fromId: params.fromId,
					toId: params.toId,
				});
				return {
					content: [{ type: "text", text: "Error: summary must not be empty." }],
					details: { ok: false, reason: "empty_summary" },
					isError: true,
				};
			}

			const entries = getProjectedEntries(ctx);
			const fromIdx = entries.findIndex((item) => item.sourceEntry.id === params.fromId);
			const toIdx = entries.findIndex((item) => item.sourceEntry.id === params.toId);

			if (fromIdx === -1 || toIdx === -1) {
				writeLog("compress_rejected", {
					turnIndex: turnCounter,
					reason: "id_not_found",
					fromId: params.fromId,
					toId: params.toId,
				});
				return {
					content: [
						{
							type: "text",
							text: `Error: entry ID not found in current visible context (fromId=${params.fromId}, toId=${params.toId}). Call context_map to get current IDs.`,
						},
					],
					details: { ok: false, reason: "id_not_found" },
					isError: true,
				};
			}

			if (fromIdx > toIdx) {
				writeLog("compress_rejected", {
					turnIndex: turnCounter,
					reason: "inverted_range",
					fromId: params.fromId,
					toId: params.toId,
				});
				return {
					content: [{ type: "text", text: "Error: fromId appears after toId in context." }],
					details: { ok: false, reason: "inverted_range" },
					isError: true,
				};
			}

			const { start, end } = resolveSpanBounds(entries, fromIdx, toIdx);
			const slice = entries.slice(start, end + 1);

			if (slice.some((item) => !item.editable)) {
				writeLog("compress_rejected", {
					turnIndex: turnCounter,
					reason: "crosses_non_editable",
					fromId: params.fromId,
					toId: params.toId,
				});
				return {
					content: [
						{
							type: "text",
							text: "Error: range crosses a non-editable entry (e.g. branch_summary or bashExecution). Compress the editable spans before and after it separately.",
						},
					],
					details: { ok: false, reason: "crosses_non_editable" },
					isError: true,
				};
			}

			const headEntry = pickHeadEntry(entries, start, end);
			if (!headEntry) {
				writeLog("compress_rejected", {
					turnIndex: turnCounter,
					reason: "no_valid_head",
					fromId: params.fromId,
					toId: params.toId,
				});
				return {
					content: [
						{
							type: "text",
							text: "Error: range has no valid entry to hold the summary (only orphaned toolResult or errored/aborted assistant entries).",
						},
					],
					details: { ok: false, reason: "no_valid_head" },
					isError: true,
				};
			}

			const targetIds = slice.map((item) => item.sourceEntry.id);
			const queuedIds = new Set(pendingCompressions.flatMap((p) => p.targetIds));
			if (targetIds.some((id) => queuedIds.has(id))) {
				writeLog("compress_rejected", {
					turnIndex: turnCounter,
					reason: "overlaps_pending",
					fromId: params.fromId,
					toId: params.toId,
				});
				return {
					content: [
						{
							type: "text",
							text: "Error: range overlaps another compression already queued for this turn. Combine them into one span or wait for next turn.",
						},
					],
					details: { ok: false, reason: "overlaps_pending" },
					isError: true,
				};
			}

			const estTokensBefore = slice.reduce((acc, item) => acc + estimateTokens(item.messages[0]?.content), 0);
			const estTokensSummary = estimateTokens(summary);
			const estTokensSaved = Math.max(0, estTokensBefore - estTokensSummary);

			const entry: PendingCompression = {
				fromId: params.fromId,
				toId: params.toId,
				summary,
				resolvedFromId: slice[0].sourceEntry.id,
				resolvedToId: slice[slice.length - 1].sourceEntry.id,
				headId: headEntry.sourceEntry.id,
				targetIds,
				estTokensBefore,
				estTokensSummary,
				estTokensSaved,
			};
			pendingCompressions.push(entry);

			writeLog("compress_queued", {
				turnIndex: turnCounter,
				model: ctx.model?.id ?? null,
				fromId: entry.fromId,
				toId: entry.toId,
				resolvedFromId: entry.resolvedFromId,
				resolvedToId: entry.resolvedToId,
				headId: entry.headId,
				targetIds: entry.targetIds,
				targetCount: entry.targetIds.length,
				estTokensBefore,
				estTokensSummary,
				estTokensSaved,
				summary,
			});

			const expandedNote =
				entry.resolvedFromId !== entry.fromId || entry.resolvedToId !== entry.toId
					? ` (aligned to ${entry.resolvedFromId}..${entry.resolvedToId} to keep tool call/result pairs intact)`
					: "";

			return {
				content: [
					{
						type: "text",
						text: `Queued compression of ${targetIds.length} entries${expandedNote}: ~${formatK(estTokensBefore)} -> ~${formatK(estTokensSummary)} tok (saving ~${formatK(estTokensSaved)} tok). Will apply at turn end.`,
					},
				],
				details: {
					ok: true,
					targetCount: targetIds.length,
					estTokensBefore,
					estTokensSummary,
					estTokensSaved,
				},
			};
		},
	});

	pi.on("tool_result", (event, ctx) => {
		if ((event as { parentToolCallId?: string }).parentToolCallId) return;
		if (!Array.isArray(event.content) || event.content.length === 0) return;

		const usage = ctx.getContextUsage?.();
		const ctxTok = usage?.tokens ?? lastUsage?.ctxTokens ?? null;
		if (ctxTok == null) return;

		const ctxWin = usage?.contextWindow ?? null;
		const ctxPart = ctxWin ? `${formatK(ctxTok)}/${formatK(ctxWin)} (${Math.round((ctxTok / ctxWin) * 100)}%)` : formatK(ctxTok);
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
		if (!appended) {
			nextContent.push({ type: "text", text: meter.trimStart() });
		}

		const patch: Record<string, unknown> = { content: nextContent };
		if ((event as { structuredContent?: unknown }).structuredContent !== undefined) {
			patch.structuredContent = (event as { structuredContent?: unknown }).structuredContent;
		}
		return patch;
	});

	pi.on("turn_end", (event, ctx) => {
		turnCounter += 1;
		const outcome = (event as { outcome?: string }).outcome ?? "completed";
		const snap = outcome === "completed" ? parseUsage(event.message) : null;
		const ctxUsage = ctx.getContextUsage?.();

		writeLog("turn_metrics", {
			turnIndex: turnCounter,
			outcome,
			model: ctx.model?.id ?? null,
			ctxTokens: snap?.ctxTokens ?? null,
			reportedCtxTokens: ctxUsage?.tokens ?? null,
			ctxWindow: ctxUsage?.contextWindow ?? null,
			input: snap?.input ?? null,
			cacheRead: snap?.cacheRead ?? null,
			cacheWrite: snap?.cacheWrite ?? null,
			output: snap?.output ?? null,
			turnCost: snap ? Math.round(snap.cost * 100000) / 100000 : null,
			cumCost: Math.round(cumCost * 10000) / 10000,
			cacheHitPct: snap?.cacheHitPct ?? null,
			pendingCompressions: pendingCompressions.length,
		});

		if (lastApplied && outcome === "completed" && snap) {
			writeLog("post_compress_turn", {
				turnIndex: turnCounter,
				appliedAtTurn: lastApplied.appliedAtTurn,
				ranges: lastApplied.ranges,
				totalTargetCount: lastApplied.totalTargetCount,
				totalEstTokensSaved: lastApplied.totalEstTokensSaved,
				ctxBefore: lastApplied.ctxBefore,
				ctxAfter: snap.ctxTokens,
				actualCtxDelta: lastApplied.ctxBefore != null ? snap.ctxTokens - lastApplied.ctxBefore : null,
				inputUncached: snap.input,
				cacheRead: snap.cacheRead,
				cacheWrite: snap.cacheWrite,
				cacheHitPct: snap.cacheHitPct,
				turnCost: Math.round(snap.cost * 100000) / 100000,
			});
			lastApplied = null;
		}

		if (pendingCompressions.length === 0) return;

		const queued = pendingCompressions;
		pendingCompressions = [];

		if (outcome !== "completed") {
			writeLog("compress_discarded", {
				turnIndex: turnCounter,
				reason: `turn_outcome_${outcome}`,
				discardedCount: queued.length,
			});
			return;
		}

		const priorEntries = [...((event as { entries?: Array<Record<string, unknown>> }).entries ?? [])];
		if (priorEntries.some((e) => e.type === "compaction")) {
			writeLog("compress_skipped", {
				turnIndex: turnCounter,
				reason: "prior_compaction_in_turn_end",
				skippedCount: queued.length,
			});
			return;
		}

		const currentTurnIds = new Set<string>();
		const msgEntryId = (event as { messageEntryId?: string }).messageEntryId;
		if (msgEntryId) currentTurnIds.add(msgEntryId);
		const toolResultIds = (event as { toolResultEntryIds?: string[] }).toolResultEntryIds ?? [];
		for (const id of toolResultIds) currentTurnIds.add(id);

		const alreadyEdited = new Set<string>();
		for (const e of priorEntries) {
			if (e.type === "context_edit" && typeof e.targetId === "string") {
				alreadyEdited.add(e.targetId);
			}
		}

		const draftEntries: Array<Record<string, unknown>> = [...priorEntries];
		const appliedRanges: AppliedCompressionBatch["ranges"] = [];
		let totalTargetCount = 0;
		let totalEstTokensSaved = 0;

		for (const item of queued) {
			if (item.targetIds.some((id) => currentTurnIds.has(id) || alreadyEdited.has(id))) {
				writeLog("compress_skipped", {
					turnIndex: turnCounter,
					reason: "target_conflict_at_turn_end",
					fromId: item.resolvedFromId,
					toId: item.resolvedToId,
				});
				continue;
			}

			const replacementText = `[Compressed span ${item.resolvedFromId}..${item.resolvedToId} (${item.targetIds.length} entries, ~${formatK(item.estTokensBefore)} tok)]\n${item.summary}`;

			draftEntries.push({
				type: "context_edit",
				targetId: item.headId,
				replacement: { content: replacementText },
			});
			alreadyEdited.add(item.headId);

			for (const id of item.targetIds) {
				if (id === item.headId) continue;
				draftEntries.push({
					type: "context_edit",
					targetId: id,
					replacement: null,
				});
				alreadyEdited.add(id);
			}

			appliedRanges.push({
				fromId: item.resolvedFromId,
				toId: item.resolvedToId,
				targetCount: item.targetIds.length,
				estTokensSaved: item.estTokensSaved,
			});
			totalTargetCount += item.targetIds.length;
			totalEstTokensSaved += item.estTokensSaved;

			writeLog("compress_applied", {
				turnIndex: turnCounter,
				model: ctx.model?.id ?? null,
				fromId: item.resolvedFromId,
				toId: item.resolvedToId,
				headId: item.headId,
				omittedCount: item.targetIds.length - 1,
				targetIds: item.targetIds,
				estTokensBefore: item.estTokensBefore,
				estTokensSummary: item.estTokensSummary,
				estTokensSaved: item.estTokensSaved,
				summary: item.summary,
			});
		}

		if (appliedRanges.length === 0) return;

		lastApplied = {
			appliedAtTurn: turnCounter,
			ranges: appliedRanges,
			totalTargetCount,
			totalEstTokensSaved,
			ctxBefore: snap?.ctxTokens ?? null,
		};

		return { entries: draftEntries };
	});
}
