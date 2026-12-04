# Antigravity is optional

## What changed

* `[brain].engine` accepts `"providers"`. With it Helios starts, chats, uses tools and speaks without
  the Antigravity CLI installed (`agy_cli.command()` empty) — covered by
  `test_antigravity_is_not_needed_to_start_or_talk`.
* The Antigravity engine is untouched: `engine = "antigravity"` runs exactly as before (real `agy`
  CLI, persistent session, same PreToolUse gate). This repo's own setting is still `antigravity` until
  the owner has provider keys and `helios ai test` passes.
* Switching: `helios ai engine providers` (or `antigravity`), then `helios restart`.

## Settings

```toml
[ai]
antigravity_enabled = true       # false = never used, not even as a fallback
fallback_to_antigravity = false  # off by default
fallback_fast_window = 15        # seconds
```

Dashboard: Model limits card > AI provider > "Fallback to Antigravity" checkbox.
CLI: `helios ai antigravity on|off|fallback-on|fallback-off`.

## Fallback rule (no double long requests)

The provider engine answers with Antigravity **only** when all of these hold:

1. `fallback_to_antigravity` and `antigravity_enabled` are true;
2. every provider route failed **before any output** was shown;
3. the whole provider attempt took **less than** `fallback_fast_window` seconds (0 = never);
4. agy is installed.

So a slow provider request is never re-run on Antigravity, and there are never two expensive
requests in flight for one message: the provider request has already ended (failed fast) before agy
starts. The user sees a status line saying Antigravity answered this time. Covered by
`test_antigravity_fallback_only_when_enabled` and `test_slow_failures_are_never_rerun_on_antigravity`.

## Dashboard

The AI provider section shows whether Antigravity is installed, enabled, the active engine, and the
fallback state, next to the provider engine's own status.

## Fix found by the benchmark (2026-12-05): agy 1.5.24 broke every agy run

The installed agy (1.5.24) now emits a `system_message` step **before** its PreInvocation hook
writes Helios's gate marker. `agy_cli.consume_turn` checked the marker at the first non-user step,
so every run — helper calls, background agents, and the live session — was killed as
"gate failure (marker)" after ~28 s, although agy itself answered. The check now runs at the first
**model** step (`system_message` is skipped). The guarantee is unchanged: no model output or tool
step is accepted before the marker proves Helios's hooks loaded (tests:
`test_system_message_step_before_the_marker_is_not_a_gate_failure`,
`test_system_message_does_not_excuse_a_missing_marker`).

## Still Antigravity-only

Background agents (side agents, missions, research, leads, discovery, Gmail drafts) still run through
`agy_cli`. Without agy they don't run; chat, tools, memory, reminders and voice do.
