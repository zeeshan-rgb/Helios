# Helios AI performance report

## Update 2026-12-23: first reply 25-33 s -> 4 s (agy 1.5.31)

Measured live through `AntigravityBrain` (real persona, memory digest and both MCP servers), one run each:

| Message | Before | After |
|---|---|---|
| First message after start (session pre-warmed) | 25.5-33.7 s | **4.0 s** |
| First message after "New chat" | cold start; 15.0 s with re-warm only | **3.8 s** |
| Next messages | 4.1-4.7 s | 3.1-3.7 s |

(The 33.7 s run, and possibly the 15.0 s one, overlapped with a test run; 25.5 s had the machine to itself.)

* Cause: agy connects MCP servers and builds its prompt only on a session's FIRST message. Starting the
  process early never triggered that. `agy_cli.prime()` now sends one tiny hidden message in the
  background (~13 s, ~37k input tokens per app start / new chat; `[antigravity] prime = false` turns it off).
* New chats, loaded chats and context refreshes now start their session in the background.
* Found on the way: agy ignored Helios's whole rules file (no trigger header, and over its 24000-byte
  limit). Fixed in `agy_cli.write_rules()`; the context grew by ~10k tokens because it is now really read.
* Tried, no measurable gain: lower thinking levels (low / medium vs default high) and running without the
  user's agy plugins (halves the tokens, same speed). Neither was changed.

Measured 2026-12-05 on this PC (Windows 11, no GPU) with `helios ai bench 5 --no-tools`
(`helios/ai_bench.py`). Raw rows: `data/ai/bench-20261205-045017.json` (gitignored).
Only measured values are reported; nothing is estimated.

## Antigravity (agy 1.5.24, account default model) — VERIFIED (measured)

Prompt: "In one short sentence: what is the capital of France?" Tools denied.

| Mode | Trials | Success | TTFT median / p95 | Total median / p95 |
|---|---|---|---|---|
| Cold: new `agy -p` process per request (how helper calls and background agents run) | 5 | 100% | 32.8 s / 35.6 s | 33.3 s / 36.3 s |
| Warm: turns on one persistent session (how live chat runs) | 5 | 100% | 14.2 s / 30.3 s | 14.8 s / 30.7 s |

* The warm p95 is the **first** turn on the new session (30.3 s): agy starts lazily, so its startup
  cost lands on the first message (the 46 ms "session start" is only the process spawn). Turns 2–5
  were 13.2–15.2 s to first token.
* Each agy turn reported ~27k input tokens (agy's own system prompt) for a one-line question.
* Before the gate-check fix (see docs/HELIOS_ANTIGRAVITY_OPTIONAL.md) **every** agy run failed on
  this PC: 0/10, ~28 s each.

## Free providers via FreeLLM — BLOCKED BY USER SETUP

No provider key is configured on this PC, so `free-fast` and `free-smart` could not be measured.
What *was* measured:

| Case | Result |
|---|---|
| Gateway not running, request to free-fast / free-smart | fails in ~2.7 s per attempt (Windows takes ~2 s to report a refused localhost connection). Was ~5.5 s before refused connections stopped being retried. |
| Gateway start (Helios-supervised, no keys) | healthy and loopback-verified within the 15 s start window |

To produce the provider numbers (and tool-call success rates, which this run skipped):

```powershell
helios ai setup groq
helios ai setup cerebras
helios ai test
helios ai bench 10
```

`bench` reports, per route and phase (cold = first request, warm = the rest): success rate,
TTFT and total median / p95, tool-call success (a `get_time` call with a valid `city`), upstream
provider/model as reported by the gateway, failovers and failure reasons. Then replace the
"BLOCKED" section above with the new file's summary.

## What to expect (not measured here)

Free OpenAI-compatible providers usually answer in well under a few seconds to first token, which
would be a large improvement over agy's 13–33 s on this machine — **but that is not verified for
this PC** and must come from the benchmark above. Free tiers also rate-limit (HTTP 429); Helios
honours Retry-After, cools the provider down and fails over to the next route.

## Latency controls in Helios

First-token timeout 25 s (12 s for voice), whole-request 180 s, connect 5 s, at most one retry for
connect *timeouts* only, no retry after output, 60 s cooldown per failing provider. All in `[ai]`.
