import { describe, expect, test } from "bun:test";
import astraGuidance from "../extensions/astra-guidance";
import solGuidance from "../extensions/sol-guidance";
type Handler = (event: Record<string, unknown>, ctx: Record<string, unknown>) => unknown;
function emitFor(extension: typeof astraGuidance) {
	const handlers = new Map<string, Handler>();
	const stub = { on(name: string, handler: Handler) { handlers.set(name, handler); } };
	extension(stub as Parameters<typeof astraGuidance>[0]);
	return (name: string, event: Record<string, unknown>, ctx: Record<string, unknown>) => handlers.get(name)?.(event, ctx);
}
const ctx = (modelId: string) => ({ model: { id: modelId, provider: "openai-codex" } });
const makePayload = () => ({
	other: "keep",
	text: { verbosity: "low" as string, format: { type: "text" } },
	input: [
		{ role: "system", content: "- Be concise in your responses\nKeep system rule" },
		{ role: "developer", content: "- Be concise in your responses\nKeep developer rule" },
		{ role: "user", content: "- Be concise in your responses\nUser text" },
	],
});
const cases = [
	{ name: "astra", extension: astraGuidance, matching: ["gpt-6.2-astra", "gpt-6.2-astra-pro"], nonMatching: ["gpt-6.4-astra", "gpt-6.2-sol"] },
	{ name: "sol", extension: solGuidance, matching: ["gpt-6.2-sol"], nonMatching: ["gpt-6.3-astra", "gpt-6.2-astra"] },
];
describe("guidance extensions", () => {
	for (const c of cases) {
		for (const modelId of c.matching) {
			test(`${c.name} ${modelId} sets working_style and patches the request`, () => {
				const emit = emitFor(c.extension);
				const sections: Record<string, string> = { other_section: "keep-other" };
				emit("before_agent_start", { systemPromptOptions: { sections } }, ctx(modelId));
				expect(sections.working_style?.length).toBeGreaterThan(0);
				expect(sections.other_section).toBe("keep-other");
				const payload = makePayload();
				const original = structuredClone(payload);
				const result = emit("before_provider_request", { payload }, ctx(modelId)) as ReturnType<typeof makePayload>;
				expect(result.text.verbosity).toBe("medium");
				expect(result).toMatchObject({ other: "keep", text: { format: { type: "text" } } });
				expect(result.input[0]?.content).toBe("Keep system rule");
				expect(result.input[1]?.content).toBe("Keep developer rule");
				expect(result.input[2]).toEqual(original.input[2]);
				expect(payload).toEqual(original);
			});
		}
		for (const modelId of c.nonMatching) {
			test(`${c.name} ${modelId} clears own working_style, preserves others, and leaves the request alone`, () => {
				const emit = emitFor(c.extension);
				const sections: Record<string, string> = { other_section: "keep-other" };
				const event = { systemPromptOptions: { sections } };
				emit("before_agent_start", event, ctx(c.matching[0] ?? ""));
				expect(typeof sections.working_style).toBe("string");
				emit("before_agent_start", event, ctx(modelId));
				expect(sections.working_style).toBeUndefined();
				sections.working_style = "foreign guidance";
				emit("before_agent_start", event, ctx(modelId));
				expect(sections.working_style).toBe("foreign guidance");
				expect(sections.other_section).toBe("keep-other");
				const payload = makePayload();
				const original = structuredClone(payload);
				expect(emit("before_provider_request", { payload }, ctx(modelId))).toBeUndefined();
				expect(payload).toEqual(original);
			});
		}
	}
	test("astra gpt-6.3-astra sets GUIDANCE_63, leaves concise rule and verbosity unchanged", () => {
		const emit = emitFor(astraGuidance);
		const guidance62Sections: Record<string, string> = {};
		emit("before_agent_start", { systemPromptOptions: { sections: guidance62Sections } }, ctx("gpt-6.2-astra"));
		expect(guidance62Sections.working_style).toContain("Write as a senior colleague");
		const sections: Record<string, string> = { other_section: "keep-other" };
		emit("before_agent_start", { systemPromptOptions: { sections } }, ctx("gpt-6.3-astra"));
		expect(sections.working_style).toContain("User intent beats skill ceremony");
		expect(sections.working_style).toContain("evaluate the feedback on its merits");
		expect(sections.working_style).toContain("check with the user before substituting a different result");
		expect(sections.working_style).toContain("leaving out internal deliberations");
		expect(sections.working_style).not.toBe(guidance62Sections.working_style);
		expect(sections.other_section).toBe("keep-other");
		const payload = makePayload();
		const original = structuredClone(payload);
		expect(emit("before_provider_request", { payload }, ctx("gpt-6.3-astra"))).toBeUndefined();
		expect(payload.text.verbosity).toBe("low");
		expect(payload.input[0]?.content).toBe("- Be concise in your responses\nKeep system rule");
		expect(payload.input[1]?.content).toBe("- Be concise in your responses\nKeep developer rule");
		expect(payload.input[2]).toEqual(original.input[2]);
		expect(payload).toEqual(original);
	});
	test("astra switching 6.2 to 6.3 to non-matching updates and clears working_style", () => {
		const emit = emitFor(astraGuidance);
		const sections: Record<string, string> = { other_section: "keep-other" };
		const event = { systemPromptOptions: { sections } };
		emit("before_agent_start", event, ctx("gpt-6.2-astra"));
		const guidance62 = sections.working_style;
		expect(guidance62).toContain("Write as a senior colleague");
		emit("before_agent_start", event, ctx("gpt-6.3-astra"));
		const guidance63 = sections.working_style;
		expect(guidance63).toContain("User intent beats skill ceremony");
		expect(guidance63).not.toBe(guidance62);
		emit("before_agent_start", event, ctx("gpt-6.2-sol"));
		expect(sections.working_style).toBeUndefined();
		expect(sections.other_section).toBe("keep-other");
		emit("before_agent_start", event, ctx("gpt-6.3-astra"));
		expect(sections.working_style).toBe(guidance63);
		emit("before_agent_start", event, ctx("gpt-6.4-astra"));
		expect(sections.working_style).toBeUndefined();
		sections.working_style = "foreign guidance";
		emit("before_agent_start", event, ctx("gpt-6.2-sol"));
		expect(sections.working_style).toBe("foreign guidance");
		expect(sections.other_section).toBe("keep-other");
		const payload = makePayload();
		const original = structuredClone(payload);
		expect(emit("before_provider_request", { payload }, ctx("gpt-6.4-astra"))).toBeUndefined();
		expect(payload).toEqual(original);
	});
});
