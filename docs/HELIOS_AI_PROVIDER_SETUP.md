# Setting up Helios's AI providers (Windows)

Helios can run on free AI providers through a small local router (FreeLLM) instead of the
Antigravity CLI. Nothing here needs Antigravity. Keys never go in chat, in the repo, or in `.env`
files: you type them into a hidden prompt and they are stored in `config/secrets.toml`
(gitignored, and the AI itself is not allowed to read it).

## 1. Node.js 20+

Check: `node --version`. If missing, install the Windows LTS build from https://nodejs.org (or
`winget install OpenJS.NodeJS.LTS`). If Node isn't on PATH, set `[ai.gateway].node` to node.exe.

## 2. FreeLLM (once, outside the repo — heavy files live on D:)

```powershell
git clone https://github.com/Devansh-365/freellm.git D:\Helios\tools\freellm
cd D:\Helios\tools\freellm
corepack enable
pnpm install --frozen-lockfile
pnpm --filter @freellm/gateway run build
```

Helios expects `D:\Helios\tools\freellm\apps\gateway\dist\index.mjs` (change `[ai.gateway].dir`
otherwise). This install was built from commit `c13768a` (2026-11-25). You do not run FreeLLM
yourself: Helios starts it, forces it onto 127.0.0.1:3417, checks that, and stops it on exit.

## 3. Add at least one free provider key

```powershell
helios ai setup groq
```

Supported: `groq`, `cerebras`, `cloudflare` (asks for your account id too), and `gemini`, `mistral`,
`nim`, `github`. With the default privacy (`no-training`) only providers whose terms Helios verified
as not training on your data get the key — currently **Groq, Cerebras, Cloudflare**. The setup
command prints each provider's verdict and source. Groq + Cerebras together give good failover.

Sign-up pages:
* Groq: https://console.groq.com/keys
* Cerebras: https://cloud.cerebras.ai
* Cloudflare Workers AI: https://dash.cloudflare.com (API token with Workers AI + account id)

One key per provider — Helios refuses lists of keys (that would be quota stacking).
Remove one with `helios ai remove <provider>`.

## 4. Test for real

```powershell
helios ai test
```

Starts the gateway if needed, checks reachability, then makes one chat request and one tool-call
request per profile route and records what works. Anything that fails is listed with its reason.

## 5. Switch Helios's engine

```powershell
helios ai engine providers
helios restart
```

(`helios ai engine antigravity` switches back.) Restarting drops the current conversation session.

## 6. Use it

* Dashboard > Model limits card > **AI provider**: gateway state, configured providers, last turn's
  route and upstream model, per-route success / TTFT median-p95 / failovers / 429s, cooldowns,
  model pin (Auto / Fast / General / Smart), Antigravity fallback toggle, gateway restart.
* Type `/smart …` or `/fast …` to force a profile for one message.
* `helios ai status`, `helios ai pin smart`, `helios ai pin auto`, `helios ai profile auto`.
* Benchmark: `helios ai bench 5` (add `--no-agy` to skip Antigravity).

## Optional

* Ollama (local, private): install from https://ollama.com, pull a model, then set
  `[ai.gateway].ollama_models = "llama3.1"`.
* Antigravity fallback: `helios ai antigravity fallback-on` — only used when every provider failed
  fast (see docs/HELIOS_ANTIGRAVITY_OPTIONAL.md).
* Web search for the provider engine uses Helios's own `web_search` tool and its configured backend.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "No provider keys yet" | `helios ai setup groq` |
| "gateway not running" / "didn't come up" | `logs/freellm.log`; check step 2's `dist\index.mjs` exists; `helios ai gateway status` |
| "port 3417 is taken" | another program uses it: set `[ai.gateway].port` |
| "refused: gateway bound to …" | FreeLLM tried to listen beyond loopback; Helios killed it (security log). Make sure `tools/freellm_loopback.mjs` exists. |
| Replies but no tools | `helios ai test` — the tool probe for that route failed; routes without verified tools are skipped when tools are offered |
| Key not used | its provider isn't verified no-training; see `helios ai setup <provider>` output / `[ai].trusted_providers` |
