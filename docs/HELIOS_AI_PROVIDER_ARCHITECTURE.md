# Helios AI provider architecture (engine = "providers")

Status date: 2026-12-05. Labels follow docs/HELIOS_IMPLEMENTATION_STATUS.md.

## Why

Until now every Helios conversation ran on the Antigravity CLI (`agy`). The audit (below) found
that agy was not just "the model": it was the **agent** — it ran the tool loop, talked to Helios's
MCP servers and its built-in file/terminal/web tools, with every call passing Helios's PreToolUse
gate (`hooks/agy_pretool.py` -> `hooks/pretooluse.decide()`). Helios could not run without it.

The provider engine moves the agent loop **into Helios** and gets models from a local, self-hosted
router, so Helios starts and talks without agy. Antigravity stays available as an engine and as an
explicitly-enabled, fast-failure-only fallback.

## Phase 1 audit (summary)

| Area | Finding |
|---|---|
| agy usage | Live chat (`agy_brain.AntigravityBrain`, persistent stream-json session), helper JSON calls (`llm.complete_json` -> `agy_cli.complete_json`), background agents: side agents, missions, research, leads, discovery, Gmail drafts (`agy_cli.run_agent` / `run_once`). |
| Orchestration | **agy performs agent orchestration Helios did not implement** for the antigravity engine: the multi-step tool loop and MCP client. Kept (agy remains an engine); re-implemented in Helios for the provider engine (`provider_brain.py` + `ai_tools.py`). |
| Tools | MCP servers from `config/mcp.json`: `computer` (cua-driver) and `helios` (`mcp/helios_server.py`, 117 tools) + agy's built-ins. |
| Gate | `hooks/pretooluse.decide()`: side-role outbound deny -> protected paths -> screen/panic/lock -> SSRF -> manifests -> YOLO (not for never_yolo) -> classify allow -> ask the owner. |
| Streaming | SSE events model/token/tool/usage/done/error; the voice daemon feeds `token` events straight to TTS. |
| Memory | Persona + memory digest per turn; history in `db.conversation_messages`. |
| Lite brain | `lite_brain.py` had its own curated tools and did **not** pass every call through `decide()`. The provider engine does. |
| Tests | Baseline 2026-12-05: 1190 tests, 6 failing (real DNS for a test domain, aged fixture dates) — both fixed in this work. |

## Phase 2: router evaluation

Metadata from the GitHub API on 2026-12-04/05. Star counts were recorded but **not trusted** as a
quality signal (one repo created in April 2026 reports 62k stars). Only FreeLLM was installed.

| Repo | Lang / licence | Verdict |
|---|---|---|
| **Devansh-365/freellm** | TypeScript, MIT, 271 files, pushed 2026-11-25 | **Chosen.** OpenAI-compatible; meta-models `free` / `free-fast` / `free-smart`; streaming; tool calls passed through; per-provider circuit breakers + key rotation; `X-FreeLLM-Privacy: no-training` routing; `/v1/status` with real counters; response headers naming the upstream provider/model; master-key auth. Small enough to read. Gaps fixed by Helios: binds 0.0.0.0 (forced to 127.0.0.1 + verified), privacy catalog dated 2026-04 (Helios re-checked, stricter). |
| tashfeenahmed/freellmapi | TypeScript, MIT, ~1700 files | Secondary candidate per spec. Much larger surface (UI, DB, many providers) for the same job; would be a second overlapping router. Not installed. |
| kaiser-data/free-llm-proxy-router | Go, MIT | Reasonable proxy, but duplicates FreeLLM; not installed. |
| MajidAsghariTabrizi/free-best-router | JS, MIT, 62 files, created 2026-09 | Young, small; no advantage over FreeLLM. |
| alienz-dev/llm-router | Python, **no licence** | Rejected: no licence. |
| nabinkhadka/free-llm-api | Python, Apache-2.0, 28 files, idle since 2026-07 | Too thin (no failover/privacy routing). |
| YeomanYe/free-llm-router | TypeScript, **no licence**, 2 stars | Rejected: no licence. |
| Gmagl/omniroute | MIT, ~15,900 files, single push day | Rejected: includes "live account catalog for Claude, Codex, Copilot, AGY" and quota-weighted routing across accounts — account/session reuse and quota circumvention, which the spec forbids. |

One router, one process. No second routing service is installed or maintained.

## Components

```
dashboard / voice / telegram ── server.py (/message, /ai/status, /ai/action)
                                   │
                         ProviderBrain (helios/provider_brain.py)   ← engine = "providers"
            persona + memory digest (privacy-gated) + history + profile choice
                                   │  agent loop (max_steps), SSE events
          ┌────────────────────────┼─────────────────────────┐
  ProviderManager (ai_providers.py) │              ToolRegistry (ai_tools.py)
  routes, timeouts, retries,        │        core tools + find_tools, JSON-schema
  failover, cooldowns, cancel,      │        validation, dedup, panic, redaction
  stats (data/ai/requests.jsonl)    │        EVERY call -> pretooluse.decide()
          │                         │                      │
  FreeLLM gateway (ai_gateway.py)   │            McpHub: Helios MCP + computer MCP
  node, 127.0.0.1:3417 only,        │            (same servers agy used) + builtins
  master-key auth, keys from        │
  secrets.toml [freellm_keys]       └── optional: AntigravityBrain fallback (off by default)
          │
  Groq / Cerebras / Cloudflare (no-training) … others only when allowed by privacy
```

### Provider manager (`helios/ai_providers.py`)
`generate_response`, `generate_stream`, `execute_tool_call`, `list_models`, `get_provider_status`,
`get_model_capabilities`, `cancel_request`, `health_check`, plus `record_verified` / `forget_verified`.
Profiles map to ordered routes (`provider:model`). Configured in `[ai]`; defaults in `DEFAULTS`.

### Tools (`helios/ai_tools.py`)
Helios owns tool execution. The registry offers a small core set (free-tier context limits) and a
`find_tools` meta-tool that activates more Helios MCP tools by keyword. A call is refused when the
tool is unknown, not offered this turn, malformed JSON, or fails the tool's JSON schema; identical
side-effecting calls in one turn run once; the panic flag stops everything; then
`pretooluse.decide()` — the **same** gate agy used, now in-process with the owner's approval routed
through the dashboard permission broker. Model output is never an authorization decision.

### Gateway supervision (`helios/ai_gateway.py`, `tools/freellm_loopback.mjs`)
Helios launches FreeLLM with a Node preload that forces every `listen()` onto 127.0.0.1, then checks
the process's real listening sockets and **kills it** if anything is not loopback. It adopts an
already-running gateway only if it accepts Helios's master key. The child environment is stripped
of stray `*_API_KEY` variables and gets exactly the keys Helios configured; comma-separated key
lists (key stacking for more quota) are refused.

## Security (Phase 8)

| Requirement | How |
|---|---|
| Keys out of source | `config/secrets.toml [freellm_keys]` (gitignored, protected path the AI can't read); set only by `helios ai setup` (hidden prompt). Gateway master key in `data/.freellm_key` (gitignored, protected). `.env` / `*.env` gitignored. |
| Loopback | Preload + socket verification; non-loopback = killed + security log. |
| Gateway auth | FreeLLM `FREELLM_API_KEY` = Helios's generated key; every request sends it. |
| No keys in logs/dashboard | Gateway output passes `conf.log` redaction; status/dashboard show only "configured" names (tested). |
| Rate limits & terms | 429 -> cooldown honouring Retry-After; no retry storms (bounded retries, connect errors only). One key per provider. |
| No quota circumvention / account reuse | Key stacking refused; omniroute rejected; no Antigravity/Google token extraction. |
| Private data to free providers | Memory digest only sent when `[ai].privacy` is `no-training`/`local`; the gateway is asked for no-training routing; and Helios withholds keys of providers whose terms it could not verify as no-training (below). |

### Provider training terms (Helios check, 2026-12-05)

| Provider | Verdict | Basis |
|---|---|---|
| Groq | no-training | Groq "Your data" docs; ZDR option in Data Controls. Retention wording is inconsistent across Groq's pages. |
| Cerebras | no-training | Cerebras help centre: prompts / API requests and responses not retained. |
| Cloudflare Workers AI | no-training | Workers AI privacy/data-usage docs. |
| Gemini (free tier) | **trains** | Gemini API Additional Terms: unpaid usage may improve Google products, human review. |
| Mistral (Experiment/free) | **trains unless opted out** | Mistral help centre; opt out in Admin Console > Privacy. FreeLLM calls it "configurable". |
| NVIDIA NIM (trial) | **unverified** | Trial use is governed by NVIDIA API Trial Terms §2-3, which could not be confirmed as no-training. FreeLLM's catalog cites service terms for NIM, not the trial. |
| GitHub Models | **unverified** | No Models-specific statement found. |

In private modes only verified providers receive a key; the owner can add a provider to
`[ai].trusted_providers` after checking it (e.g. Mistral after opting out). These are web checks,
not legal review — re-check before relying on them.

## Files

New: `helios/ai_providers.py`, `ai_gateway.py`, `ai_tools.py`, `provider_brain.py`, `ai_admin.py`,
`ai_bench.py`, `tools/freellm_loopback.mjs`, `tools/ui_harness.py`, `tests/test_ai_providers.py`.
Changed: `brain_factory.py`, `llm.py`, `server.py`, `app.py`, `dashboard.py`, `ui/dashboard.js`,
`hooks/pretooluse.py` (optional in-process `role` / `asker`; default behaviour unchanged),
`protected.py`, `voice/bridge.py`, `helios_cli.py`, `config/settings.toml`, `.gitignore`,
`tests/conftest.py`, `tests/test_sources_phase6.py`.

FreeLLM itself lives outside the repo at `D:/Helios/tools/freellm` (commit `c13768a`, 2026-11-25).
