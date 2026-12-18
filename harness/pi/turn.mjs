/**
 * Minimal zero-tool Pi (@mariozechner/pi-agent-core) single-turn runner for Restworld.
 *
 * Reads a JSON turn payload from stdin:
 *   { "model": "deepseek/deepseek-v4.1-flash-1214", "base_url": "...", "messages": [...], "temperature": 0.3, "max_tokens": 512 }
 * and prints:
 *   { "answer": "<model text>", "request": {...}, "response": {...} }
 *
 * Enforces tools: [] so untrusted in-game MUD text can never invoke local tools.
 */
import { readFileSync } from "node:fs";
import { Agent } from "@mariozechner/pi-agent-core";

const input = JSON.parse(readFileSync(0, "utf8"));
const {
    model: modelId = "deepseek/deepseek-v4.1-flash-1214",
    base_url: baseUrl = process.env.PI_BASE_URL || "https://openrouter.ai/api/v1",
    messages,
    temperature,
    max_tokens,
    response_format,
    context_window,
} = input;

const apiKey = process.env.OPENROUTER_API_KEY || process.env.FREEAI_API_KEY || process.env.OPENAI_API_KEY || "local";

const model = {
    id: modelId,
    name: modelId,
    api: "openai-completions",
    provider: baseUrl.includes("openrouter.ai") ? "openrouter" : "openai-compatible",
    baseUrl,
    reasoning: false,
    input: ["text"],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    contextWindow: Number.isInteger(context_window) && context_window >= 4096
        ? context_window
        : modelId.startsWith("deepseek/deepseek-v4.1-flash")
            ? 1048576
            : 131072,
    maxTokens: max_tokens ?? 512,
    compat: {
        supportsStore: false,
        supportsDeveloperRole: false,
        supportsReasoningEffort: false,
        maxTokensField: "max_tokens",
    },
};

const context = messages.slice(1, -1).map(({ role, content }) => role === "user"
    ? { role, content, timestamp: Date.now() }
    : {
        role,
        content: [{ type: "text", text: content }],
        timestamp: Date.now(),
        api: model.api,
        provider: model.provider,
        model: model.id,
        stopReason: "stop",
    });

let request;
const agent = new Agent({
    initialState: {
        systemPrompt: messages[0].content,
        model,
        tools: [],
        messages: context,
    },
    getApiKey: () => apiKey,
    onPayload(payload) {
        if (request || payload.tools?.length || payload.tool_choice) {
            throw new Error("Expected one inference request with zero tools");
        }
        request = {
            ...payload,
            temperature: temperature ?? 0.3,
            max_tokens: max_tokens ?? 512,
            ...(response_format ? { response_format } : {}),
        };
        return request;
    },
});

await agent.prompt(messages.at(-1).content);
const response = agent.state.messages.at(-1);
const answer = response.content?.filter(part => part.type === "text");
if (!request || response.role !== "assistant" || response.stopReason !== "stop"
    || answer?.length !== 1
    || response.content.some(part => part.type !== "text" && part.type !== "thinking")) {
    throw new Error(response.errorMessage || "Expected one text response from Pi");
}
console.log(JSON.stringify({ answer: answer[0].text, request, response }));
