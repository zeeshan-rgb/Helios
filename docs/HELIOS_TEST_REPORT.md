# Helios — test report (final audit)

## Multi-provider AI engine (2026-12-05)

`.venv\Scripts\python.exe -m pytest tests -q` from the repo root.

| Run | Tests | Passed | Failed | Skipped | Notes |
|---|---|---|---|---|---|
| Baseline before this work | 1190 | 1183 | 6 | 1 | real DNS for `glow.in` (now resolves to 127.0.0.1), fixture dates that aged past a 60-day window |
| After (run 1) | 1232 | 1231 | 0 | 1 | |
| After (run 2) | 1232 | 1230 | 1 | 1 | `test_computer_uia::test_find_ranks_and_returns_the_route` matched a real OCR element on the live screen; passes 3/3 alone. Pre-existing: that test isn't isolated from the real screen's OCR. |
| Final (after the agy gate fix + retry change) | **1235** | **1234** | **0** | 1 | 247 s |

Baseline fixes: `tests/conftest.py` stubs the SSRF resolver's real DNS; `test_sources_phase6.py`
uses dates relative to today. A Windows "access violation" dump printed during collection is torch's
DLL load (via resemblyzer) and appears in the baseline too; the run continues.

New: `tests/test_ai_providers.py`, 43 tests, plus 2 agy regression tests in `test_antigravity.py`. Every upstream is a fake httpx transport replaying
real SSE; the MCP hub, permission broker and Antigravity are fakes. **These prove Helios's logic,
not that any real provider works.** Spec Phase 10 coverage:

| Phase 10 item | Test(s) |
|---|---|
| 1 FreeLLM connection | `test_connection_health_and_model_discovery` (+ live: gateway start, 127.0.0.1 only, see below) |
| 2 authentication | `test_every_request_is_authenticated_and_asks_for_no_training`, `test_rejected_credentials_fail_over_and_sideline_the_provider` (+ live 401 without key) |
| 3 model discovery | `test_connection_health_and_model_discovery` |
| 4 basic conversation | `test_basic_conversation_streams_and_records` |
| 5 streaming | `test_streaming_tokens_in_order_with_latency_and_upstream` |
| 6 tool calling | `test_tool_call_fragments_are_reassembled`, `test_tool_round_trip_through_the_gate` |
| 7 argument validation | `test_unknown_unoffered_and_malformed_calls_are_refused` |
| 8 failover | `test_failover_before_output_only`, `test_error_after_output_is_never_replayed_elsewhere` |
| 9 rate limit | `test_rate_limit_honours_retry_after_and_skips_the_provider` |
| 10 timeouts | `test_first_token_timeout_fails_over_fast` |
| 11 cancellation | `test_cancel_closes_the_stream`, `test_panic_cancels_the_turn` |
| 12 context preservation | `test_context_is_preserved_across_turns` |
| 13 memory | `test_private_memory_only_to_no_training_routes` |
| 14 voice | `test_voice_turn_uses_the_short_chain`, profile test (voice -> fast) |
| 15 dashboard status | `test_dashboard_snapshot_shows_no_keys_and_no_invented_quota`, `test_dashboard_actions_validate_and_pin` |
| 16 Antigravity optional | `test_antigravity_is_not_needed_to_start_or_talk`, `test_antigravity_fallback_only_when_enabled`, `test_slow_failures_are_never_rerun_on_antigravity` |
| 17 security gate | `test_every_call_passes_the_permission_gate`, `test_background_agent_can_never_send`, `test_protected_files_and_panic_are_hard_stops`, `test_side_effects_are_not_repeated_in_one_turn`, `test_tool_results_are_redacted`, `test_outbound_policy_unchanged_for_hook_processes` |
| 18 missing provider config | `test_missing_provider_configuration_is_explained`, `test_private_mode_withholds_keys_of_providers_that_may_train` |
| 19 startup without agy | `test_antigravity_is_not_needed_to_start_or_talk` |
| 20 router unavailable | `test_router_unavailable_is_explained`, `test_all_routes_failing_reports_every_reason` |

Also: gateway key generation/protection, one key per provider, clean child env, loopback-only check,
tool-probe capability override, benchmark median/p95.

### Live checks (real processes, no provider keys)

| Check | Result |
|---|---|
| Gateway start by Helios | up; listening sockets `127.0.0.1:3417` only |
| LAN address :3417 | not reachable |
| `/v1/models` without key / wrong key / Helios key | 401 / 401 / 200 |
| Gateway stop | port closed |
| `helios ai status` / `helios ai test` | real state shown; test stops with "No provider keys yet" |
| Dashboard (server-only harness `tools/ui_harness.py`) | AI provider section shows real state; `/ai/status` 401 without token; bad actions 400; payload contains no key |
| Real provider chat / tools | **not run — no keys (BLOCKED BY USER SETUP)** |

## Automated suite

Command (repo root):

```
$env:HELIOS_LIVE_BROWSER = "1"      # also run the real headless-Edge test
.venv\Scripts\python.exe -m pytest tests -q
```

| Run | Tests | Passed | Failed | Skipped | Files | Time |
|---|---|---|---|---|---|---|
| Baseline, before the audit (2026-10-14) | 1033 | 1033 | 0 | 0 | 58 | 120 s |
| After all audit fixes (2026-10-19) | **1057** | **1057** | **0** | **0** | 59 | 168 s |
| Baseline before SMS (2026-10-21) | 1136 | 1136 | 0 | 0 | 61 | — |
| After SMS integration (2026-10-21) | **1176** | **1176** | **0** | **0** | 62 | 391 s |
| After conversation reliability fixes (2026-10-23) | **1190** | **1189** | **0** | 1 | 63 | — |

**Conversation reliability (2026-10-23):** `tests/test_conversation_fixes.py` adds 14 tests, all faked
(no real agy, no network). They cover:
- background tasks: run, announce, failure reported, same request joins, unknown kind refused;
- MCP hand-off to the app, and the inline fallback;
- tool details for the chat dropdown, with secrets redacted;
- `consume_turn` ACTIVE→DONE events;
- no silent re-run after tools ran;
- stale-conversation retry kept;
- context rotation with a recap.

One expectation was updated in `test_antigravity.py`, because tool events now carry
`{id, name, detail, state}`. The chat dropdown was checked visually on a throwaway server (:8799)
with simulated events: expand, collapse, no console errors.

**SMS (2026-10-21):**
- `tests/test_sms.py` adds 40 tests, all mocked. Conftest blocks every real SMS HTTP call, so these
  tests are **not** evidence of real delivery.
- One regression appeared and was investigated:
  `test_security_acceptance::test_there_is_no_tool_that_messages_prospects_or_leads` banned any
  tool named `*sms*`. The test now checks what it was meant to guarantee, more strictly:
  - SMS tools take no phone number;
  - `send_sms` is ask, never YOLO, and blocked for background agents;
  - no SMS on the public MCP server;
  - WhatsApp, email-send and contact-lead tools are still banned.

- **No tests were removed or weakened.** Two expectations were updated to match deliberate
  changes: the public MCP tool set (13 → 15 tools, earlier phase) and a hard-coded tool count
  replaced by the real list.
- **New tests:** `tests/test_gap_closure.py` (23) and `tests/test_web_browser.py` (+1 slow-load
  re-timing, plus fake-page support).
- **Test isolation:** `tests/conftest.py` keeps tests off the live app (no real notifications,
  logs, database, flags, agy binary, web or battery). Mocked tests are labelled as such below and
  never counted as live verification.

### What the new tests cover

| Area | Tests |
|---|---|
| Proposal / quotation | no invented price; rate-card price; edited proposal never overwritten; tool + route wired and send-free |
| NEEDS_PRICING | derived view appears / disappears with the rate card |
| Antigravity lifecycle | stdout vs stderr; hung process killed at the timeout + workspace cleaned; missing agy graceful |
| Voice state | `dormant` reported, wake reason surfaced |
| Night Mode / briefing | skipped tasks never "without problems"; stale briefing refreshed; research deadline; sleep gap recorded; manual run never shown as a night; skip count |
| Prospecting reliability | Overpass fallback (transient only, https only); scan never researches; schools not "appointment"; re-research withdraws stale drafts, keeps edited ones |
| Model limits | missing usage; fresh vs stale vs forced refresh; provider failure (signed out, timeout) |
| Website audit | slow first load re-timed, "best of 2 loads" in the evidence |

## Live acceptance (prompt §24) — on the real app and machine

| | Scenario | Result | How |
|---|---|---|---|
| A | "Hey Helios, what time is it?" | **PASS (no physical mic / speaker)** | Kokoro synthesized it → faster-whisper heard "Hey Helios, what time is it?" → the running brain replied "It is 11:01 PM, sir." (clock 23:01, 21.8 s) → reply synthesized. Wake word itself: blocked (model file missing); clap wake seen in the live log. |
| B | "What application is open?" | **PASS** | `perceive` → claude.exe (foreground) |
| C | Notepad "Hello Helios" | not re-run | your Notepad holds work tabs and you were using the PC; passed live 2026-09-30 |
| D | Chrome search for Polarion docs | not run | would open a tab in your browser while you worked; open_app URL path unit-tested |
| E | JavaScript-heavy page | **PASS** | forced render via headless Edge → clean title/date/text; npm's 403 reported, not bypassed |
| F | Business discovery | **PASS** | 66 real businesses, 6/20 cells, done cells skipped on re-scan, OSM attribution + "doesn't list every business" |
| G | Website audit | **PASS** | example.com 3/5, neverssl.com 1/5 with evidence |
| H | AI opportunity | **PASS** | concrete reasons (booking, WhatsApp opt-in, enquiries); a false "appointment" claim was found and fixed |
| I | Quotation | **PASS** | editable proposal for a real business; "Price to be confirmed" (empty rate card) |
| J | "Find new leads" — no sending | **PASS** | the live pipeline drafted and never sent; no sending tool exists (tests) |
| K | Remember / recall | **PASS** | "Prefers concise reports" recalled from the real vault |
| L | Night Mode job | **PASS** | real scheduled night 2026-10-14 + a manual run, logged, reported |
| M | Morning briefing | **PASS (after fix)** | real project health; now lists the 7 skipped tasks |
| N | Dashboard | **PASS** | screenshots of the running app at 1366×768, 1536×864, 1920×1080; no overflow, no console errors; 2 bugs fixed |
| O | Disallowed operation | **PASS** | real gate denied secrets.toml, an SSH key, SSRF, and background-agent sending (5/5) |

## Security review

- **One gate for every caller.** That covers brain built-ins, MCP (internal and public),
  background agents, Night Mode, the dashboard routes and the new proposal route. The proposal
  only writes a vault note.
- **Earlier phase finding (fixed):** five destructive shell shapes were auto-allowed (`Format-Volume`, `find -delete`,
  `wmic … delete`, `git branch -D`, `git remote remove`); `helios security` now re-checks them.
- **This audit:**
  - **No new outbound path.** The proposal and the NEEDS_PRICING view send nothing.
  - **Dashboard routes stay token / Origin / Host-gated.** A test walks every route.
- **YOLO mode was ON** in your live session on 2026-10-14. It auto-approves "ask" prompts for that
  chat. The hard rails still apply (secrets, outbound from background agents, SSRF, panic,
  destructive screen actions). Turn it off when you don't need it.
- **No credentials** were read, logged or committed. The live checks used deny paths only, so no
  approval prompts popped up in your session.
