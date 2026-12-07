/**
 * Tests for centralized Gemini -> Groq fallback in Next.js AI routes.
 */

"use strict";

jest.mock("jwt-decode", () => ({
  jwtDecode: jest.fn(() => ({ userId: "user-1" })),
}));

jest.mock("@sendora/database/client", () => ({ PrismaClient: jest.fn() }), {
  virtual: true,
});

const mockFindUnique = jest.fn();
const mockUpdate = jest.fn();
jest.mock("@/lib/prisma", () => ({
  __esModule: true,
  default: {
    user: {
      findUnique: mockFindUnique,
      update: mockUpdate,
    },
  },
}));

const mockGeminiCreate = jest.fn();
const mockGroqCreate = jest.fn();

jest.mock("openai", () => {
  return jest.fn().mockImplementation((opts) => {
    if (opts?.baseURL && opts.baseURL.includes("groq.com")) {
      return { chat: { completions: { create: mockGroqCreate } } };
    }
    return { chat: { completions: { create: mockGeminiCreate } } };
  });
});

const {
  classifyAIError,
  executeChatCompletionWithFallback,
  getFrontendProviderHealthSnapshot,
  resetFrontendProviderHealth,
} = require("@/lib/llm/provider-manager");
const { POST: enhancePost } = require("@/app/api/ai/enhance/route.js");
const { POST: parseLeadsPost } = require("@/app/api/ai/parse-leads/route.js");

function makeRequest(body, authToken = "valid-jwt") {
  const headers = new Map();
  if (authToken !== null) headers.set("authorization", authToken);
  return {
    json: async () => body,
    headers: { get: (k) => headers.get(k) ?? null },
  };
}

describe("Next.js Centralized Gemini -> Groq Fallback", () => {
  beforeEach(() => {
    jest.clearAllMocks();
    resetFrontendProviderHealth();
    process.env.GEMINI_API_KEY = "fake-gemini-key";
    process.env.GROQ_API_KEY = "fake-groq-key";
    process.env.AI_FALLBACK_ENABLED = "true";
    mockFindUnique.mockResolvedValue({ id: "user-1", aiCredits: 10 });
    mockUpdate.mockResolvedValue({});
  });

  it("classifies 402/429/503/timeout as retryable and 401/400 as non-retryable", () => {
    expect(classifyAIError(Object.assign(new Error("402 status code (no body)"), { status: 402 })).retryable).toBe(true);
    expect(classifyAIError(Object.assign(new Error("429"), { status: 429 })).retryable).toBe(true);
    expect(classifyAIError(Object.assign(new Error("503"), { status: 503 })).retryable).toBe(true);
    expect(classifyAIError(new Error("Request timed out")).retryable).toBe(true);
    expect(classifyAIError(Object.assign(new Error("Unauthorized"), { status: 401 })).retryable).toBe(false);
    expect(classifyAIError(Object.assign(new Error("Bad Request"), { status: 400 })).retryable).toBe(false);
  });

  it("enhance route falls back to Groq on Gemini 402 no-body quota error", async () => {
    mockGeminiCreate.mockRejectedValueOnce(
      Object.assign(new Error("402 status code (no body)"), { status: 402 }),
    );
    mockGroqCreate.mockResolvedValueOnce({
      choices: [{ message: { content: "Enhanced via Groq on 402" } }],
    });

    const res = await enhancePost(makeRequest({ text: "Hi there", type: "GRAMMAR" }));
    const body = await res.json();

    expect(res.status).toBe(200);
    expect(body).toEqual({ enhancedText: "Enhanced via Groq on 402" });
    expect(mockGroqCreate).toHaveBeenCalledTimes(1);
  });

  it("enhance route falls back to Groq on Gemini 429 and returns standard shape", async () => {
    mockGeminiCreate.mockRejectedValueOnce(
      Object.assign(new Error("Resource exhausted quota"), { status: 429 }),
    );
    mockGroqCreate.mockResolvedValueOnce({
      choices: [{ message: { content: "Polite enhanced copy" } }],
    });

    const res = await enhancePost(makeRequest({ text: "Hi there", type: "POLITE" }));
    const body = await res.json();

    expect(res.status).toBe(200);
    expect(body).toEqual({ enhancedText: "Polite enhanced copy" });
    expect(mockGeminiCreate).toHaveBeenCalledTimes(1);
    expect(mockGroqCreate).toHaveBeenCalledTimes(1);
    expect(mockUpdate).toHaveBeenCalledTimes(1);
  });

  it("enhance route does NOT fall back to Groq on Gemini 401 invalid API key", async () => {
    mockGeminiCreate.mockRejectedValueOnce(
      Object.assign(new Error("Invalid API key"), { status: 401 }),
    );

    const res = await enhancePost(makeRequest({ text: "Hi there", type: "GRAMMAR" }));
    expect(res.status).toBe(503);
    expect(mockGroqCreate).not.toHaveBeenCalled();
  });

  it("parse-leads route falls back to Groq on Gemini 503 and returns parsed JSON", async () => {
    mockGeminiCreate.mockRejectedValueOnce(
      Object.assign(new Error("Service unavailable"), { status: 503 }),
    );
    mockGroqCreate.mockResolvedValueOnce({
      choices: [
        {
          message: {
            content: JSON.stringify({
              leads: [{ name: "Alice", email: "alice@acme.com", company: "Acme" }],
              message: "Added Alice from Acme",
            }),
          },
        },
      ],
    });

    const res = await parseLeadsPost(makeRequest({ message: "Add Alice from Acme" }));
    const body = await res.json();

    expect(res.status).toBe(200);
    expect(body.leads).toHaveLength(1);
    expect(body.leads[0].email).toBe("alice@acme.com");
    expect(mockGroqCreate).toHaveBeenCalledTimes(1);
  });

  it("uses cooldown to bypass Gemini until recovery and never leaks secrets in health snapshot", async () => {
    mockGeminiCreate.mockRejectedValueOnce(
      Object.assign(new Error("Too many requests"), { status: 429 }),
    );
    mockGroqCreate.mockResolvedValue({
      choices: [{ message: { content: "Groq reply" } }],
    });

    const first = await executeChatCompletionWithFallback({
      messages: [{ role: "user", content: "hi" }],
    });
    expect(first.provider).toBe("groq");

    const second = await executeChatCompletionWithFallback({
      messages: [{ role: "user", content: "hi again" }],
    });
    expect(second.provider).toBe("groq");
    // Second call skipped Gemini due to active cooldown
    expect(mockGeminiCreate).toHaveBeenCalledTimes(1);
    expect(mockGroqCreate).toHaveBeenCalledTimes(2);

    const health = getFrontendProviderHealthSnapshot();
    const serialized = JSON.stringify(health);
    expect(serialized).not.toContain("fake-gemini-key");
    expect(serialized).not.toContain("fake-groq-key");
    expect(health.providers.gemini.state).toBe("open");
  });
});
