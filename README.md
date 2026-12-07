# Sendora

[![License: MIT](https://img.shields.io/badge/License-MIT-black.svg)](https://opensource.org/licenses/MIT)
[![Node.js](https://img.shields.io/badge/Node.js-%3E%3D18.0.0-black?logo=node.js)](https://nodejs.org/)
[![pnpm](https://img.shields.io/badge/pnpm-9.0.0-black?logo=pnpm)](https://pnpm.io/)
[![Next.js](https://img.shields.io/badge/Next.js-14-black?logo=next.js)](https://nextjs.org/)
[![Hono](https://img.shields.io/badge/Hono-4-black?logo=hono)](https://hono.dev/)
[![Prisma](https://img.shields.io/badge/Prisma-7-black?logo=prisma)](https://www.prisma.io/)
[![Redis](https://img.shields.io/badge/Redis-BullMQ-black?logo=redis)](https://redis.io/)
[![Python](https://img.shields.io/badge/Python-%3E%3D3.11-black?logo=python)](https://www.python.org/)

**Sendora** is a full-stack cold email outreach, campaign automation, and CRM platform built as a Turborepo monorepo. It combines a visual multi-stage sequence builder, timezone-gated BullMQ campaign scheduling, automatic SMTP/HTTPS relay delivery, IMAP reply and bounce monitoring, a campaign-scoped CRM pipeline, and a LangGraph AI assistant.

![Sendora Showcase](intro.png)

---

## Table of Contents

- [Features](#features)
- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Local Development Setup](#local-development-setup)
- [Testing & Code Quality](#testing--code-quality)
- [Environment Variables](#environment-variables)
- [Production Deployment](#production-deployment)
- [Docker Deployment](#docker-deployment)
- [License](#license)

---

## Features

### Email Campaigns & Visual Sequence Builder

- **Visual Flow Builder**: Interactive node-based campaign editor built with React Flow (`@xyflow/react`) and Dagre auto-layout (`Start`, `Email Pitch`, `Delay`, `Add Stage`, and `Outcome` nodes) paired with a Jodit rich-text template editor.
- **Multi-Stage Sequences & Delays**: Configure automated follow-up stages with custom `delayDays`, per-stage pitches, and dynamic AI subject line options.
- **Personalization & Spintax**: Render custom lead fields (`{{name}}`, `{{company}}`, custom JSON attributes) via Hogan.js alongside spintax variations (`{Hello|Hi|Hey}`).
- **Timezone-Gated Scheduling**: Restrict campaign dispatches to configured delivery windows (`MORNING`, `EVENING`, `NIGHT`, `MIDNIGHT`), active days of the week, and user timezones via an hourly BullMQ scheduler (`0 * * * *`).
- **Immediate Send & Delivery Diagnostics**:
  - Manually trigger a campaign batch (`POST /api/campaign/[id]/trigger`) or send an immediate single-lead email (`POST /api/campaign/[id]/lead/[leadId]/send-immediately`, test or live mode).
  - Inspect per-lead **Lead Delivery Diagnostics** (`GET /api/campaign/[id]/lead/[leadId]/diagnostics`) for scheduler eligibility, credit availability, delivery window checks, mailbox assignment, concurrency lock status, and message timeline.

### Sending Accounts, Deliverability & Hybrid HTTPS Relay

- **Multi-Mailbox Management & Rotation**: Connect multiple SMTP/IMAP accounts (Gmail App Passwords, Custom SMTP/IMAP) with connection verification (`POST /email/test-imap`), per-credential `dailyLimit` caps, and automatic rotation across active mailboxes.
- **SMTP Port Fallback & HTTPS Email Relay**: `sendMailWithFallback` tries the primary SMTP port and automatically falls back between ports `465` (SSL/TLS) and `587` (STARTTLS). When outbound SMTP ports are blocked by cloud firewalls (such as Render Free Tier), it falls back to the authenticated Next.js HTTPS relay endpoint (`POST /api/email/relay`) using `INTERNAL_RELAY_SECRET`.
- **IMAP Reply & Bounce Monitoring**: Recurring in-process BullMQ IMAP worker (`*/10 * * * *`) powered by `imapflow`, `mailparser`, and `email-bounce-parser` detects incoming replies, parses bounce notifications, updates lead statuses, and stops follow-ups automatically once a lead replies.
- **Email Verification**: Built-in MillionVerifier integration (`GET /api/verify-email`) with per-user API keys and optional campaign-level `ignoreVerification` override.
- **Per-Lead Redis Concurrency Locks**: Atomic Redis send locks (`lock:lead:send:<leadId>`) prevent duplicate concurrent dispatches to the same lead.

### Campaign-Scoped CRM Pipeline

- **Drag-and-Drop Kanban Board**: Manage leads across customizable pipeline stages (`@dnd-kit`) with `StageManager` support for stage ordering, colors, and `Won` / `Lost` flags.
- **Add New & Existing Leads Separately**:
  - **Add New Lead**: Imports a brand-new contact into the campaign and automatically creates its CRM deal in the initial stage.
  - **Add Existing Leads**: Lists existing `CampaignEmail` records in the campaign that do not yet have a `CrmDeal`, with search, multi-select, and single/bulk deal creation (`/api/crm/deals/create-for-lead`, `/api/crm/deals/bulk-create`) without re-importing contacts.
- **Database-Level Duplicate Prevention**: Enforces one CRM deal per campaign lead via transactional checks and a Prisma unique constraint (`@@unique([leadId])` on `CrmDeal`).
- **Remove from CRM**: Remove deals from Kanban cards or the detail panel via `DELETE /api/crm/deals/[id]` inside a database transaction—cleaning up `CrmActivity` records while keeping the underlying `CampaignEmail` intact in the campaign.
- **Lead Detail Panel & Activity Timeline**: Switch deal stages and log activities (`NOTE`, `CALL`, `MEETING`, `LINKEDIN`, `TASK`, `OTHER`) alongside automatic `STAGE_CHANGE` audit entries.

### Analytics, Tracking & Unified Inbox

- **Open & Reply Tracking**: 1x1 open-tracking pixel (`GET /tracking/open` and `GET /api/tracking/open`) logging `CampaignOpen` events, plus campaign daily stats, funnels, lead growth charts, and activity feeds.
- **Unified Campaign Inbox**: View lead conversations (`GET /api/inbox/[campaign_id]`) and send threaded replies directly from the dashboard (`POST /api/inbox/[campaign_id]/reply`).

### Lead Lists, Discovery & AI Workflows

- **Lead Lists**: Organize prospects into reusable `LeadList` collections with CSV import/export (`papaparse`), inline editing, and campaign importing.
- **Natural-Language Lead Extraction**: Parse unstructured lead descriptions into structured records via `POST /api/ai/parse-leads` using the Gemini -> Groq fallback manager (with optional OpenAI fallback when neither key is configured).
- **Background Enrichment & Domain Discovery**: Trigger.dev integration for asynchronous domain lead discovery (`POST /api/lead/find-from-domain`) and email enrichment (`POST /api/lead/enrich`).
- **AI Pitch Enhancement**: Rewrite email copy (`POLITE`, `GRAMMAR`, `PROFESSIONAL`, `INFORMAL`, `HUMOUR`) via `POST /api/ai/enhance` with automatic Gemini -> Groq failover while preserving HTML tags and `{{...}}` placeholders.
- **LangGraph AI Agent (`apps/agents`)**: FastAPI + LangGraph ReAct agent with SSE streaming (`/chat/stream`), synchronous fallback (`/chat`), LLM circuit-breaker diagnostics (`GET /health/llm`), persistent `AgentChatMessage` history, and tool-calling across campaigns, pitches, lead lists, contacts, inbox, credentials, and dashboard analytics.

### Centralized AI Provider Fallback (Gemini -> Groq)

Sendora uses **Google Gemini** as the primary LLM provider and **Groq** (`langchain-groq` in Python / Groq OpenAI-compatible API in Next.js) as the automatic secondary fallback provider across both the LangGraph agent (`apps/agents/src/llm/`) and Next.js AI routes (`apps/sendora-frontend/lib/llm/provider-manager.js`):

- **LangChain/LangGraph Compatibility**: `ResilientChatModel` and `ResilientStructuredRunnable` preserve `.invoke()`, `.ainvoke()`, `.stream()`, `.astream()`, `.bind_tools()`, and `.with_structured_output()` without restarting the LangGraph workflow or duplicating already-executed tool side effects.
- **Intelligent Error Classification**: Automatically fails over to Groq only on retryable failures (`429` rate limit/quota, `402`, `408` timeout, `500`/`502`/`503`/`504`/`529` server errors, and network/connection failures); non-retryable client, auth, permission, configuration, or schema errors (`400`/`422`, `401`, `403`, `404`) surface cleanly without silent masking.
- **Secondary Groq Model Step-Down**: When Groq encounters retryable TPM/rate-limit bursts (`429`/`413`), requests can step down from `GROQ_MODEL` (default `openai/gpt-oss-120b`) to `GROQ_FALLBACK_MODEL` (default `openai/gpt-oss-20b`).
- **Redis-Backed Circuit Breaker & Auto-Recovery**: Tracks Gemini health in Redis (`sendora:ai:health:<provider>:state`, falling back to in-memory tracking if Redis is unavailable), applies differentiated cooldowns (`30s` rate limit, `45s` transient failure, `300s` quota exhaustion), coordinates single-flight `half_open` recovery probes via `sendora:ai:health:<provider>:probe_lock`, and automatically restores Gemini as primary once healthy.
- **Frontend Transparency & Health Diagnostics**: The Next.js UI remains agnostic to which provider served a response, while `GET /health/llm` on `apps/agents` reports provider states, active models, and configuration status without exposing secrets.

### Credits, Billing, Onboarding & Auth

- **Credits & Dodo Payments**: Dual credit system tracking **Email Credits** (1 credit deducted per sent email) and **AI Credits**, recorded in `CreditTransaction` with Dodo Payments checkout link generation (`POST /api/payments/create`).
- **Authentication**: JWT-based auth supporting email/password (`bcryptjs`) and Google OAuth 2.0 Sign-In (`@react-oauth/google` + `google-auth-library`).
- **Interactive Onboarding Tour**: Guided React Joyride v3 walkthrough persisted via `User.tourCompleted`.

---

## Architecture

Sendora is organized as a **pnpm** + **Turborepo** monorepo spanning a Next.js frontend/BFF, a Hono + BullMQ mail worker backend, a Python LangGraph agent service, and a shared `@sendora/database` Prisma package.

```mermaid
flowchart TD
    subgraph Client["Client & Next.js Layer (apps/sendora-frontend - Vercel)"]
        UI[Next.js 14 App Router\nReact 18 + SWR + Zustand + React Flow]
        API[Next.js API Routes\nAuth / CRM / Analytics / AI / Billing]
        Relay[HTTPS Email Relay\nPOST /api/email/relay]
    end

    subgraph Services["Backend & AI Services"]
        BE[Hono API & BullMQ Workers\napps/sendora-backend - Render :8100]
        AG[LangGraph FastAPI Agent\napps/agents - Python :8050]
    end

    subgraph Data["Data & Queue Layer"]
        DB[(PostgreSQL\nNeon / Prisma 7)]
        RD[(Redis\nUpstash / Render / Local\nBullMQ + Locks + AI Circuit Breaker)]
    end

    subgraph Mail["Mail Transport & Monitoring"]
        SMTP[Nodemailer SMTP\nPorts 465 / 587]
        IMAP[ImapFlow Listener\nReplies & Bounce Parser]
        MX[Recipient Mail Servers]
    end

    UI -->|SWR / REST| API
    API -->|Queue & Diagnostics| BE
    API -->|SSE /chat/stream| AG
    AG -->|Tool Calls| API
    AG -->|AI Health & Probe Locks| RD
    API -->|Prisma ORM| DB
    BE -->|Prisma ORM| DB
    BE -->|Queues & Send Locks| RD
    BE -->|Direct SMTP| SMTP
    BE -->|Port 465/587 Blocked Fallback| Relay
    Relay -->|SMTP via Vercel| SMTP
    SMTP -->|Outbound Mail| MX
    MX -->|Replies & Bounces| IMAP
    IMAP -->|Sync Status| DB
```

---

## Tech Stack

| Layer | Technologies |
| --- | --- |
| **Frontend** | Next.js 14 (App Router), React 18, Tailwind CSS, Radix UI, Framer Motion, SWR, Zustand, `@xyflow/react`, `@dnd-kit`, Chart.js / Recharts, React Joyride v3, Jodit |
| **Backend API & Workers** | Node.js (ESM), Hono 4, TypeScript (`tsx`), BullMQ, `ioredis` |
| **AI Service & Fallback** | Python 3.11+, FastAPI, Uvicorn, LangGraph, LangChain (`langchain-openai`, `langchain-groq`), Google Gemini primary (`GEMINI_API_KEY`) -> Groq fallback (`GROQ_API_KEY`, `openai/gpt-oss-120b` / `openai/gpt-oss-20b`), Redis circuit breaker, LangSmith |
| **Database & ORM** | PostgreSQL (Neon / Local), Prisma 7 (`@prisma/adapter-pg`, `pg`) |
| **Email & Transport** | Nodemailer, ImapFlow, `mailparser`, `email-bounce-parser`, Hogan.js, `html-to-text` |
| **Integrations** | Google OAuth 2.0, Dodo Payments, MillionVerifier, Trigger.dev |
| **Monorepo & Testing** | pnpm 9 workspaces, Turborepo 2, Jest, Vitest, Pytest, Ruff, ESLint, Prettier |

---

## Project Structure

```text
denshees/
├── apps/
│   ├── sendora-frontend/            # Next.js 14 app, API routes, CRM, builder, HTTPS relay (port 3000)
│   │   ├── app/
│   │   │   ├── (auth)/              # Login, signup, onboarding
│   │   │   ├── (protected)/         # Dashboard, campaigns (leads, CRM, builder, analytics, settings), lists, settings
│   │   │   └── api/                 # REST endpoints (auth, campaign, contacts, crm, inbox, ai, email/relay, payments)
│   │   ├── components/              # UI primitives, Kanban CRM, React Flow builder, analytics, Joyride tour
│   │   ├── lib/                     # Prisma client, Gemini/OpenAI helpers, LLM fallback manager, CRM helpers, SWR fetcher
│   │   ├── store/                   # Zustand auth and campaign stores
│   │   └── __tests__/               # Jest unit & API test suites (AI fallback, CRM deals, analytics, tour)
│   │
│   ├── sendora-backend/             # Hono API + BullMQ campaign & IMAP workers (port 8100)
│   │   ├── src/
│   │   │   ├── config/              # Redis connection
│   │   │   ├── controllers/         # IMAP test, health check, open-tracking handlers
│   │   │   ├── jobs/                # Campaign eligibility & email batching jobs
│   │   │   ├── queues/              # BullMQ queues & cron schedulers
│   │   │   ├── routes/              # /queue, /tracking, /email, /health, /ping
│   │   │   ├── services/            # Email delivery, IMAP sync, diagnostics, credentials
│   │   │   ├── utils/               # SMTP port fallback, HTTPS relay client, Hogan/spintax helpers
│   │   │   ├── workers/             # BullMQ worker processors
│   │   │   └── __tests__/           # Vitest unit & pipeline tests
│   │   ├── Dockerfile               # Standalone backend container
│   │   ├── Dockerfile.monorepo      # Monorepo backend container (used by root docker-compose.yml)
│   │   └── docker-compose.yml       # Standalone backend + Redis compose file
│   │
│   └── agents/                      # Python FastAPI + LangGraph ReAct agent service (port 8050)
│       ├── src/
│       │   ├── llm/                 # Centralized Gemini -> Groq fallback, circuit breaker, health & error classification
│       │   └── ...                  # server.py, agent.py, tools.py, state.py, config.py, db.py
│       ├── tests/                   # Pytest suites (including test_llm_fallback.py)
│       ├── Dockerfile
│       └── pyproject.toml
│
├── packages/
│   ├── database/                    # @sendora/database: Prisma 7 schema, migrations, generated client
│   ├── eslint-config/               # Shared ESLint configs
│   └── typescript-config/           # Shared tsconfig bases
│
├── scripts/
│   └── setup.sh                     # Environment template copy, install, and initial Prisma migration script
├── docker-compose.yml               # Full production stack (nginx-proxy, frontend, backend, agents, redis)
├── pnpm-workspace.yaml
└── turbo.json
```

---

## Local Development Setup

### Prerequisites

- **Node.js**: `>= 18.0.0`
- **pnpm**: `9.0.0` (`corepack enable`)
- **PostgreSQL**: Local PostgreSQL or cloud instance (e.g., [Neon](https://neon.tech))
- **Redis**: Local Redis server on port `6379`, Docker Redis, or Upstash Redis
- **Python**: `>= 3.11` (optional, required only when running `apps/agents`)

### 1. Clone and Install Dependencies

```bash
git clone https://github.com/ANKITDANDOTIYA/Sendora.git
cd Sendora
pnpm install
```

### 2. Configure Environment Files

Run the setup script (macOS/Linux/Git Bash) or copy `.env.example` files manually:

```bash
bash scripts/setup.sh
```

Or on PowerShell:

```powershell
Copy-Item apps/sendora-frontend/.env.example apps/sendora-frontend/.env
Copy-Item apps/sendora-backend/.env.example apps/sendora-backend/.env
Copy-Item apps/agents/.env.example apps/agents/.env
```

Fill in your database, Redis, JWT, Google OAuth, and AI keys in each `.env` file.

### 3. Generate Prisma Client & Apply Migrations

```bash
pnpm --filter @sendora/database db:generate
pnpm --filter @sendora/database db:migrate
```

### 4. Start the Application

Ensure Redis is running, then start the monorepo dev servers from the repository root:

```bash
pnpm dev
```

This starts:

- **Frontend (`sendora-frontend`)**: `http://localhost:3000`
- **Backend (`sendora-backend`)**: `http://localhost:8100`

*(Optional)* Start the Python AI agent service in a separate terminal:

```bash
cd apps/agents
python -m venv .venv
# Activate venv, then:
pip install -e ".[dev]"
uvicorn src.server:app --reload --port 8000
```

> **Note:** On port `8000` locally, set `AGENT_URL=http://localhost:8000` in `apps/sendora-frontend/.env` (matching `.env.example`). In Docker Compose, `agents` listens on `8050`.

---

## Testing & Code Quality

```bash
# Run frontend Jest suites (from apps/sendora-frontend)
pnpm --filter sendora-frontend test

# Run backend Vitest suites
pnpm --filter sendora-backend test

# Run monorepo linting and type checking
pnpm lint
pnpm check-types

# Run production build (stop `next dev` first so `.next` is not overwritten while developing)
pnpm build
```

For the Python agent service (`apps/agents`):

```bash
cd apps/agents
pytest
ruff check src tests
```

---

## Environment Variables

All global Turborepo build variables are declared in [`turbo.json`](turbo.json). Keep server-only secrets out of `NEXT_PUBLIC_*` variables.

### Frontend (`apps/sendora-frontend/.env`)

| Variable | Required | Description |
| --- | --- | --- |
| `DATABASE_URL` | Yes | PostgreSQL connection string (`?sslmode=require` for Neon) |
| `JWT_SECRET` | Yes | Secret for signing/verifying auth JWTs |
| `INTERNAL_RELAY_SECRET` | Yes (Prod) | Shared secret authenticating Render-to-Vercel requests to `/api/email/relay` (must match `sendora-backend`) |
| `API_KEY` | Yes | Internal API key |
| `BACKEND_URL` | Yes | Hono backend URL (`http://localhost:8100` locally or Render URL in production) |
| `AGENT_URL` | Optional | FastAPI LangGraph service URL (`http://localhost:8000` locally, `http://agents:8050` in Docker) |
| `GEMINI_API_KEY` | Yes (AI) | Google Gemini API key (primary AI provider for `/api/ai/enhance` and `/api/ai/parse-leads`) |
| `GEMINI_MODEL` | Optional | `.env.example` sets `gemini-2.5-flash` (code fallback `gemini-3.8-flash`; retired `gemini-2.0-flash` models are auto-blocked) |
| `GROQ_API_KEY` | Optional (Fallback) | Groq API key for automatic fallback on retryable Gemini quota/rate-limit/server errors |
| `GROQ_MODEL` | Optional | Primary Groq fallback model (default `openai/gpt-oss-120b`) |
| `GROQ_FALLBACK_MODEL` | Optional | Secondary Groq model for TPM/rate-limit bursts (default `openai/gpt-oss-20b`) |
| `AI_PRIMARY_PROVIDER` / `AI_FALLBACK_PROVIDER` | Optional | Provider routing names (defaults `gemini` / `groq`) |
| `AI_FALLBACK_ENABLED` | Optional | Enable/disable automatic fallback (`true` by default) |
| `AI_COOLDOWN_RATE_LIMIT_SECONDS` / `AI_COOLDOWN_TRANSIENT_SECONDS` / `AI_COOLDOWN_QUOTA_SECONDS` | Optional | Circuit-breaker cooldown overrides in seconds (defaults `30` / `45` / `300`) |
| `OPENAI_API_KEY` | Optional | OpenAI fallback (`gpt-4o-mini`) used by `/api/ai/parse-leads` only if neither `GEMINI_API_KEY` nor `GROQ_API_KEY` is set |
| `NEXT_PUBLIC_GOOGLE_CLIENT_ID` | Yes (OAuth) | Public Google OAuth 2.0 Web Client ID |
| `GOOGLE_CLIENT_ID` | Yes (OAuth) | Server-side Google OAuth 2.0 Client ID for token verification |
| `DODO_PAYMENTS_API_KEY` | Optional | Dodo Payments API key for credit checkout |
| `TRIGGER_SECRET_KEY` | Optional | Trigger.dev key for lead enrichment and domain finder tasks |
| `SMTP_USER` / `SMTP_PASS` | Optional | System SMTP credentials for transactional/support notifications |
| `SUPPORT_NOTIFY_EMAILS` | Optional | Recipient email(s) for support form submissions |
| `NEXT_PUBLIC_APP_URL` | Optional | Public frontend origin fallback |

### Backend (`apps/sendora-backend/.env`)

| Variable | Required | Description |
| --- | --- | --- |
| `PORT` | Optional | HTTP server port (default `8100`; assigned automatically on Render) |
| `DATABASE_URL` | Yes | PostgreSQL connection string (same Neon DB as frontend) |
| `REDIS_URL` | Yes* | Full Redis connection URL (`rediss://...` for Upstash/Render TLS Redis) |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` | Yes* | Alternative discrete Redis config (*if `REDIS_URL` is omitted) |
| `FRONTEND_URL` | Yes (Prod) | Vercel frontend origin(s) for CORS and automatic HTTPS relay fallback (`/api/email/relay`) |
| `BACKEND_URL` | Yes (Prod) | Public Render backend URL used in open-tracking pixel URLs |
| `INTERNAL_RELAY_SECRET` | Yes (Prod) | Shared secret matching Vercel's `INTERNAL_RELAY_SECRET` (`RELAY_SECRET` is also accepted) |

### AI Agents (`apps/agents/.env`)

| Variable | Required | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | Yes | Google Gemini API key (primary LLM provider via Google's OpenAI-compatible endpoint) |
| `GEMINI_MODEL` | Optional | `.env.example` sets `gemini-2.5-flash` (code default `gemini-3.8-flash`; retired `gemini-2.0-flash` models are auto-blocked) |
| `GROQ_API_KEY` | Optional (Fallback) | Groq API key used via `langchain-groq` when Gemini hits quota/rate-limit/server/network errors |
| `GROQ_MODEL` | Optional | Primary Groq fallback model (default `openai/gpt-oss-120b`) |
| `GROQ_FALLBACK_MODEL` | Optional | Secondary Groq model for TPM/rate-limit bursts (default `openai/gpt-oss-20b`) |
| `AI_PRIMARY_PROVIDER` / `AI_FALLBACK_PROVIDER` | Optional | Centralized provider routing (defaults `gemini` / `groq`) |
| `AI_FALLBACK_ENABLED` | Optional | Toggle automatic fallback (`true` by default) |
| `AI_REQUEST_TIMEOUT_SECONDS` | Optional | Per-request LLM timeout in seconds (default `30.0`) |
| `AI_COOLDOWN_RATE_LIMIT_SECONDS` / `AI_COOLDOWN_TRANSIENT_SECONDS` / `AI_COOLDOWN_QUOTA_SECONDS` | Optional | Circuit-breaker cooldown durations in seconds (defaults `30` / `45` / `300`) |
| `AI_PROBE_TTL_SECONDS` | Optional | Half-open recovery probe lock TTL in seconds (default `30`) |
| `REDIS_URL` | Optional | Redis URL for distributed AI circuit-breaker state and recovery probe locks (also supports `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD`; falls back to in-memory if omitted) |
| `FRONTEND_URL` / `BACKEND_URL` | Optional | Base URL of the Next.js API server (forwarded automatically from chat requests if omitted) |
| `DATABASE_URL` | Optional | PostgreSQL connection string |
| `LANGSMITH_API_KEY` / `LANGSMITH_PROJECT` / `LANGSMITH_TRACING` | Optional | LangSmith observability configuration |

---

## Production Deployment

A standard cloud topology runs **Neon** (PostgreSQL) + **Upstash / Render Redis** + **Render** (`sendora-backend`) + **Vercel** (`sendora-frontend`):

### 1. Database — Neon PostgreSQL

Run schema migrations against your Neon database before deploying:

```bash
pnpm --filter @sendora/database exec prisma migrate deploy
```

### 2. Backend & BullMQ Workers — Render

Configure a Node Web Service pointing to the monorepo root (or using `apps/sendora-backend/Dockerfile.monorepo`):

- **Build Command**: `pnpm install --frozen-lockfile && pnpm --filter @sendora/database db:generate`
- **Start Command**: `pnpm --filter sendora-backend start`
- **Required Env Vars**: `DATABASE_URL`, `REDIS_URL`, `FRONTEND_URL`, `BACKEND_URL`, `INTERNAL_RELAY_SECRET`

> **HTTPS Relay Note**: Render Free Tier blocks outbound TCP on SMTP ports `25`, `465`, and `587`. When direct SMTP times out, `sendora-backend` automatically relays mail over HTTPS (`POST ${FRONTEND_URL}/api/email/relay`) authenticated with `INTERNAL_RELAY_SECRET` (`x-relay-secret` header). Ensure `INTERNAL_RELAY_SECRET` and `FRONTEND_URL` match across Render and Vercel.

### 3. Frontend & API — Vercel

- **Root Directory**: `apps/sendora-frontend` (or repo root using Turborepo)
- **Framework Preset**: Next.js
- **Build Command**: `pnpm --filter @sendora/database db:generate && next build` (handled via `prebuild` in `apps/sendora-frontend/package.json`)
- **Required Env Vars**: `DATABASE_URL`, `BACKEND_URL`, `JWT_SECRET`, `INTERNAL_RELAY_SECRET`, `API_KEY`, `GEMINI_API_KEY`, `NEXT_PUBLIC_GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_ID`, plus optional `GROQ_API_KEY` / `AI_FALLBACK_ENABLED` and payment/Trigger.dev/support variables.

### 4. AI Agent Service — Python FastAPI (`apps/agents`)

Deploy via `apps/agents/Dockerfile` or directly with `uvicorn src.server:app --host 0.0.0.0 --port 8050` (set `AGENT_URL` on Vercel to point to this service):

- **Required Env Vars**: `GEMINI_API_KEY` (and `GROQ_API_KEY` for automatic Groq fallback), `REDIS_URL` (for shared circuit-breaker state and single-flight recovery probe locks), plus `FRONTEND_URL` if not forwarded by clients.
- **Health Checks**: `GET /health` (service liveness) and `GET /health/llm` (live Gemini/Groq circuit-breaker status and configured models).

---

## Docker Deployment

The root [`docker-compose.yml`](docker-compose.yml) provisions the full production container stack (`nginx-proxy`, `acme-companion`, `frontend`, `backend`, `agents`, and `redis`):

```bash
docker compose up --build -d
```

For running only the Hono backend and Redis locally with Docker:

```bash
docker compose -f apps/sendora-backend/docker-compose.yml up --build
```

---

## License

Distributed under the MIT License.
