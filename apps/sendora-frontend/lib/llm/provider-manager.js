import crypto from "crypto";
import OpenAI from "openai";
import * as geminiModule from "@/lib/gemini";

function safeResolveGeminiModel() {
  if (typeof geminiModule.resolveGeminiModel === "function") {
    return geminiModule.resolveGeminiModel();
  }
  return geminiModule.GEMINI_MODEL || "gemini-3.8-flash";
}

const DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b";
const DEFAULT_GROQ_FALLBACK_MODEL = "openai/gpt-oss-20b";
const GROQ_BASE_URL = "https://api.groq.com/openai/v1";

const RETRYABLE_HTTP_STATUSES = new Set([402, 408, 429, 500, 502, 503, 504, 529]);
const QUOTA_MARKERS = [
  "quota",
  "resource_exhausted",
  "resource has been exhausted",
  "insufficient_quota",
  "daily limit",
  "exceeded your current quota",
  "billing",
];
const TIMEOUT_MARKERS = ["timed out", "timeout", "etimedout", "econnreset", "deadline exceeded"];
const CONNECTION_MARKERS = [
  "econnrefused",
  "enotfound",
  "connection error",
  "connection refused",
  "fetch failed",
  "network",
  "socket hang up",
  "service unavailable",
];

let _groqClient = null;
let _groqKeyFingerprint = null;

// In-process circuit breaker state (per server instance)
const _healthState = {
  gemini: {
    state: "closed", // "closed" | "open" | "half_open"
    cooldownUntil: 0,
    cooldownReason: null,
    failureCount: 0,
    lastFailureAt: null,
    lastSuccessAt: null,
    probeToken: null,
    probeExpiresAt: 0,
  },
  groq: {
    state: "closed",
    cooldownUntil: 0,
    cooldownReason: null,
    failureCount: 0,
    lastFailureAt: null,
    lastSuccessAt: null,
    probeToken: null,
    probeExpiresAt: 0,
  },
};

export function resolveGroqModel() {
  return process.env.GROQ_MODEL?.trim() || DEFAULT_GROQ_MODEL;
}

export function resolveGroqFallbackModel() {
  const val = process.env.GROQ_FALLBACK_MODEL;
  if (val !== undefined) return val.trim();
  return DEFAULT_GROQ_FALLBACK_MODEL;
}

export function isFallbackEnabled() {
  const raw = process.env.AI_FALLBACK_ENABLED;
  if (!raw || raw.trim() === "") return true;
  return ["1", "true", "yes", "on"].includes(raw.trim().toLowerCase());
}

export function isGroqConfigured() {
  return Boolean(process.env.GROQ_API_KEY && process.env.GROQ_API_KEY.trim() !== "");
}

export function getGroqClient() {
  const apiKey = process.env.GROQ_API_KEY?.trim();
  if (!apiKey) {
    throw new Error("GROQ_API_KEY is not configured.");
  }

  const fingerprint = crypto.createHash("sha256").update(apiKey).digest("hex").slice(0, 12);
  if (_groqClient && _groqKeyFingerprint === fingerprint) {
    return _groqClient;
  }

  _groqKeyFingerprint = fingerprint;
  _groqClient = new OpenAI({
    apiKey,
    baseURL: GROQ_BASE_URL,
    maxRetries: 0,
  });
  return _groqClient;
}

/**
 * Classify an LLM provider error to determine if Groq fallback is eligible.
 */
export function classifyAIError(err) {
  const status = typeof err?.status === "number" ? err.status : err?.statusCode ?? null;
  const code = String(err?.code || "").toLowerCase();
  const message = String(err?.message || "");
  const lowered = `${message} ${code}`.toLowerCase();

  if (message.includes("GEMINI_API_KEY") || message.includes("GROQ_API_KEY")) {
    return { kind: "configuration_error", retryable: false, status };
  }
  if (status === 401) {
    return { kind: "auth_error", retryable: false, status: 401 };
  }
  if (status === 403) {
    return { kind: "permission_error", retryable: false, status: 403 };
  }
  if (status === 400 || status === 422) {
    return { kind: "bad_request", retryable: false, status };
  }
  if (status === 404) {
    return { kind: "model_not_found", retryable: false, status: 404 };
  }
  if (status === 402) {
    return { kind: "quota_exhausted", retryable: true, status: 402 };
  }
  if (status === 429) {
    const isQuota = QUOTA_MARKERS.some((m) => lowered.includes(m));
    return { kind: isQuota ? "quota_exhausted" : "rate_limit", retryable: true, status: 429 };
  }
  if (status === 413 && (lowered.includes("tokens per minute") || lowered.includes("tpm") || lowered.includes("rate limit"))) {
    return { kind: "rate_limit", retryable: true, status: 413 };
  }
  if (status === 408) {
    return { kind: "timeout", retryable: true, status: 408 };
  }
  if (status !== null && RETRYABLE_HTTP_STATUSES.has(status)) {
    return { kind: "server_error", retryable: true, status };
  }
  if (err instanceof TypeError || err instanceof ReferenceError || err instanceof SyntaxError) {
    return { kind: "programming_error", retryable: false, status };
  }
  if (TIMEOUT_MARKERS.some((m) => lowered.includes(m))) {
    return { kind: "timeout", retryable: true, status: status ?? 408 };
  }
  if (CONNECTION_MARKERS.some((m) => lowered.includes(m))) {
    return { kind: "connection_error", retryable: true, status };
  }
  if (QUOTA_MARKERS.some((m) => lowered.includes(m))) {
    return { kind: "quota_exhausted", retryable: true, status: status ?? 429 };
  }

  return { kind: "unknown_error", retryable: false, status };
}

function getCooldownSeconds(kind) {
  if (kind === "quota_exhausted") {
    return Number(process.env.AI_COOLDOWN_QUOTA_SECONDS || 300);
  }
  if (kind === "rate_limit") {
    return Number(process.env.AI_COOLDOWN_RATE_LIMIT_SECONDS || 30);
  }
  return Number(process.env.AI_COOLDOWN_TRANSIENT_SECONDS || 45);
}

function acquirePrimarySlot(provider = "gemini", now = Date.now()) {
  const entry = _healthState[provider];
  if (!entry) return { allowed: true, isProbe: false, token: null };

  if (entry.state === "closed") {
    return { allowed: true, isProbe: false, token: null };
  }

  if (entry.state === "open" && now < entry.cooldownUntil) {
    return { allowed: false, isProbe: false, token: null, reason: "cooldown_active" };
  }

  // Cooldown expired -> allow at most 1 concurrent recovery probe
  if (entry.probeToken && now < entry.probeExpiresAt) {
    return { allowed: false, isProbe: false, token: null, reason: "probe_in_flight" };
  }

  const token = crypto.randomBytes(6).toString("hex");
  entry.state = "half_open";
  entry.probeToken = token;
  entry.probeExpiresAt = now + 30000;
  return { allowed: true, isProbe: true, token, reason: "half_open_probe" };
}

function recordProviderSuccess(provider = "gemini", token = null, correlationId = "-") {
  const entry = _healthState[provider];
  if (!entry) return;
  const wasDegraded = entry.state !== "closed" || entry.failureCount > 0;
  entry.state = "closed";
  entry.cooldownUntil = 0;
  entry.cooldownReason = null;
  entry.failureCount = 0;
  entry.lastSuccessAt = Date.now();
  if (!token || entry.probeToken === token) {
    entry.probeToken = null;
    entry.probeExpiresAt = 0;
  }
  if (wasDegraded) {
    console.info(`[llm] ai_provider_recovered provider=${provider} correlationId=${correlationId}`);
  }
}

function recordProviderFailure(provider = "gemini", kind = "unknown_error", token = null, correlationId = "-") {
  const entry = _healthState[provider];
  if (!entry) return;
  const cooldownS = getCooldownSeconds(kind);
  entry.state = "open";
  entry.cooldownUntil = Date.now() + cooldownS * 1000;
  entry.cooldownReason = kind;
  entry.failureCount += 1;
  entry.lastFailureAt = Date.now();
  if (!token || entry.probeToken === token) {
    entry.probeToken = null;
    entry.probeExpiresAt = 0;
  }
  console.warn(
    `[llm] ai_provider_cooldown_opened provider=${provider} errorKind=${kind} cooldownSeconds=${cooldownS} correlationId=${correlationId}`,
  );
}

function releaseProbe(provider = "gemini", token = null) {
  const entry = _healthState[provider];
  if (!entry || !token) return;
  if (entry.probeToken === token) {
    entry.probeToken = null;
    entry.probeExpiresAt = 0;
  }
}

export function resetFrontendProviderHealth() {
  for (const key of Object.keys(_healthState)) {
    _healthState[key] = {
      state: "closed",
      cooldownUntil: 0,
      cooldownReason: null,
      failureCount: 0,
      lastFailureAt: null,
      lastSuccessAt: null,
      probeToken: null,
      probeExpiresAt: 0,
    };
  }
}

export function getFrontendProviderHealthSnapshot() {
  const now = Date.now();
  return {
    primaryProvider: process.env.AI_PRIMARY_PROVIDER?.trim() || "gemini",
    fallbackProvider: process.env.AI_FALLBACK_PROVIDER?.trim() || "groq",
    fallbackEnabled: isFallbackEnabled(),
    models: {
      gemini: safeResolveGeminiModel(),
      groq: resolveGroqModel(),
    },
    configured: {
      gemini: Boolean(process.env.GEMINI_API_KEY?.trim()),
      groq: isGroqConfigured(),
    },
    providers: Object.fromEntries(
      Object.entries(_healthState).map(([name, st]) => [
        name,
        {
          state: st.state === "open" && now >= st.cooldownUntil ? "half_open" : st.state,
          cooldownRemainingSeconds:
            st.state === "open" ? Math.max(0, Math.round((st.cooldownUntil - now) / 1000)) : 0,
          cooldownReason: st.cooldownReason,
          failureCount: st.failureCount,
        },
      ]),
    ),
  };
}

/**
 * Execute a chat completion with Gemini as primary and Groq as fallback for eligible errors.
 */
export async function executeChatCompletionWithFallback({
  messages,
  temperature,
  response_format,
  operation = "chat_completion",
  correlationId = crypto.randomBytes(6).toString("hex"),
  groqModelOverride,
}) {
  const fallbackReady = isFallbackEnabled() && isGroqConfigured();
  const primaryModel = safeResolveGeminiModel();
  const groqModel = groqModelOverride || resolveGroqModel();

  const buildPayload = (model) => {
    const payload = { model, messages };
    if (temperature !== undefined) payload.temperature = temperature;
    if (response_format !== undefined) payload.response_format = response_format;
    return payload;
  };

  const callGroq = async () => {
    const groqClient = getGroqClient();
    try {
      return {
        response: await groqClient.chat.completions.create(buildPayload(groqModel)),
        modelUsed: groqModel,
      };
    } catch (groqErr) {
      const groqClassified = classifyAIError(groqErr);
      const secondaryGroqModel = resolveGroqFallbackModel();
      if (
        groqClassified.retryable &&
        !groqModelOverride &&
        secondaryGroqModel &&
        secondaryGroqModel !== groqModel
      ) {
        console.warn(
          `[llm] ai_groq_model_fallback from=${groqModel} to=${secondaryGroqModel} reason=${groqClassified.kind} correlationId=${correlationId}`,
        );
        return {
          response: await groqClient.chat.completions.create(buildPayload(secondaryGroqModel)),
          modelUsed: secondaryGroqModel,
        };
      }
      throw groqErr;
    }
  };

  const slot = acquirePrimarySlot("gemini");

  if (!slot.allowed && fallbackReady) {
    console.warn(
      `[llm] ai_fallback_activated reason=${slot.reason} primary=gemini fallback=groq operation=${operation} correlationId=${correlationId}`,
    );
    const { response, modelUsed } = await callGroq();
    console.info(
      `[llm] ai_fallback_success provider=groq model=${modelUsed} operation=${operation} correlationId=${correlationId}`,
    );
    return { response, provider: "groq", model: modelUsed };
  }

  try {
    const geminiClient = geminiModule.getGeminiClient();
    console.info(
      `[llm] ai_provider_selected provider=gemini model=${primaryModel} operation=${operation} correlationId=${correlationId}`,
    );
    const response = await geminiClient.chat.completions.create(buildPayload(primaryModel));
    recordProviderSuccess("gemini", slot.token, correlationId);
    return { response, provider: "gemini", model: primaryModel };
  } catch (primaryError) {
    const classified = classifyAIError(primaryError);

    if (!classified.retryable) {
      releaseProbe("gemini", slot.token);
      console.error(
        `[llm] ai_primary_non_retryable_error provider=gemini errorKind=${classified.kind} status=${classified.status ?? "N/A"} operation=${operation} correlationId=${correlationId}`,
      );
      throw primaryError;
    }

    recordProviderFailure("gemini", classified.kind, slot.token, correlationId);

    if (!fallbackReady) {
      throw primaryError;
    }

    console.warn(
      `[llm] ai_fallback_activated reason=${classified.kind} primary=gemini fallback=groq operation=${operation} correlationId=${correlationId}`,
    );

    try {
      const { response, modelUsed } = await callGroq();
      console.info(
        `[llm] ai_fallback_success provider=groq model=${modelUsed} operation=${operation} correlationId=${correlationId}`,
      );
      return { response, provider: "groq", model: modelUsed };
    } catch (fallbackError) {
      const fbClassified = classifyAIError(fallbackError);
      console.error(
        `[llm] ai_fallback_failure provider=groq errorKind=${fbClassified.kind} status=${fbClassified.status ?? "N/A"} operation=${operation} correlationId=${correlationId}`,
      );
      const combined = new Error(
        `Both Gemini (${classified.kind}) and Groq (${fbClassified.kind}) failed.`,
      );
      combined.status = fbClassified.status || classified.status || 503;
      combined.cause = fallbackError;
      throw combined;
    }
  }
}
