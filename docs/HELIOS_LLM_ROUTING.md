# Helios LLM routing (provider engine)

## Profiles

| Profile | Default route | Used for |
|---|---|---|
| fast | `freellm:free-fast` | voice turns, greetings, quick questions |
| general | `freellm:free` | everyday questions |
| smart | `freellm:free-smart` | code, debugging, planning, research, multi-step work |

A route is an ordered list of `provider:model`. Override in settings, e.g.

```toml
[ai.profiles.smart]
route = ["freellm:free-smart", "freellm:free"]
```

FreeLLM's meta-models pick an upstream (Groq, Cerebras, …) themselves; the upstream that actually
answered is read from the `X-FreeLLM-Provider` / `X-FreeLLM-Model` response headers and shown in the
dashboard and request log. Helios never guesses it.

## Choosing a profile per message (`provider_brain.choose_profile`)

1. A prefix typed by you: `/fast`, `/smart`, `/general` (`/free` = general).
2. A model pinned in the dashboard or with `helios ai pin <provider:model>`.
3. A profile pinned in the dashboard or with `helios ai pin <profile>`.
4. `[ai].default_profile` when it isn't `auto`.
5. Otherwise Helios's existing task classifier (`router._heuristic`): light -> fast, medium ->
   general, heavy -> smart. Spoken turns use fast instead of general (latency).

## Tool support

Tools are sent only to routes whose capability says `tools = true`. Declared capabilities live in
`[ai.capabilities]` (the three FreeLLM meta-models are declared tool-capable). `helios ai test` makes
one real tool call per route; the result is stored in `data/ai/capabilities.json` and **overrides**
the declaration — a route that fails the probe is skipped for tool-carrying requests until a later
probe passes. If no route in a profile supports tools, the turn runs without tools and the model is
told so.

## Timeouts, retries, failover, cooldowns

| Setting (`[ai]`) | Default | Meaning |
|---|---|---|
| connect_timeout | 5 s | TCP/HTTP connect |
| first_token_timeout | 25 s | no first token -> next route |
| voice_first_token_timeout | 12 s | same, spoken turns |
| request_timeout | 180 s | whole request |
| max_retries | 1 | **connect errors only**, with backoff; 0 on voice |
| cooldown_seconds | 60 | a failing provider sits out (auth errors x5; 429 uses Retry-After, capped by max_cooldown_seconds 600) |

Rules:
* Fail over only **before any output was shown**. After output, an error ends the turn with what was
  said — a half answer is never re-asked elsewhere (that would duplicate output and side effects).
* Tool calls are executed by Helios between model steps, so a failover never re-runs a tool; identical
  side-effecting calls inside a turn are also deduplicated.
* A 429 records the time and Retry-After so the dashboard can show it; nothing is estimated.
* Cancel / panic closes the open HTTP stream immediately (`cancel_request`).

## Stats

Every attempt appends a metadata-only line to `data/ai/requests.jsonl` (route, upstream, ok/error
kind, TTFT, total, failovers, token counts) — never prompt or reply text. The dashboard and
`helios ai status` show per-route success rate, timeouts, 429s, failovers and median/p95 TTFT/total.

## Helper calls

`llm.complete_json` (memory extraction, triage, drafts) uses the provider engine when
`[brain].engine = "providers"`: tier/Claude aliases map to profiles (haiku/light -> fast, sonnet/medium
-> general, opus/heavy -> smart) and JSON mode is requested.

## Not covered yet

Background agents (side agents, missions, research, leads, discovery, Gmail drafts) still call
`agy_cli.run_agent` / `run_once`. On a machine without agy they are unavailable; see
docs/HELIOS_IMPLEMENTATION_STATUS.md.
