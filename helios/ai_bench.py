"""Live probes and benchmarks for Helios's AI engines (`helios ai test`, `helios ai bench`).

probe(): one chat + one tool-call request per route; what it proves is stored as verified
capabilities (a model that fails the tool probe is not offered tools until it passes again).

bench(): repeated trials -> median / p95 of time-to-first-token and total latency, success rate,
tool-call success, upstream provider/model, failovers and failures, per engine and phase:
  * providers: "cold" = the first request of the run, "warm" = the rest.
  * antigravity: "cold" = a fresh `agy -p` process per trial (how background jobs run),
    "warm" = turns on one persistent session (how chat runs); session start is reported apart.
    Tool calls are NOT benchmarked on agy: that would run real tools on this PC.
Only real measurements are reported; nothing is estimated. Results go to data/ai/bench-*.json.
"""

from __future__ import annotations

import json
import shutil
import time
import uuid

from . import ai_providers, conf

CHAT_PROMPT = "In one short sentence: what is the capital of France?"
TOOL_PROMPT = "What time is it in Paris right now? Use the get_time tool; do not guess."
TOOL = {"type": "function", "function": {
    "name": "get_time", "description": "Current local time in a city.",
    "parameters": {"type": "object", "properties": {"city": {"type": "string", "description": "City name"}},
                   "required": ["city"]}}}


def _tool_ok(done: dict) -> bool:
    for c in done.get("tool_calls") or []:
        if c.get("name") == "get_time":
            try:
                return bool(str(json.loads(c.get("arguments") or "{}").get("city") or "").strip())
            except ValueError:
                return False
    return False


def _row(engine, route, kind, phase, t0, *, ok, ttft=None, total=None, upstream=None, failovers=0, error=None):
    return {"engine": engine, "route": route, "kind": kind, "phase": phase, "ok": ok, "ttft_ms": ttft,
            "total_ms": total if total is not None else int((time.monotonic() - t0) * 1000),
            "upstream": upstream, "failovers": failovers, "error": error}


def provider_trial(mgr, route: str, kind: str, phase: str) -> dict:
    t0 = time.monotonic()
    msgs = [{"role": "user", "content": TOOL_PROMPT if kind == "tool" else CHAT_PROMPT}]
    try:
        d = mgr.generate_response(msgs, model=route, tools=[TOOL] if kind == "tool" else None,
                                  label="bench", max_tokens=200)
    except ai_providers.ProviderError as e:
        return _row("providers", route, kind, phase, t0, ok=False, error=f"{e.kind}: {str(e)[:160]}")
    ok = _tool_ok(d) if kind == "tool" else bool(d.get("text", "").strip())
    return _row("providers", route, kind, phase, t0, ok=ok, ttft=d.get("ttft_ms"), total=d.get("total_ms"),
                upstream=d.get("upstream_model") or d.get("upstream_provider"), failovers=d.get("failovers", 0),
                error=None if ok else ("no valid get_time call" if kind == "tool" else "empty reply"))


def probe(mgr, route: str) -> dict:
    """One chat + one tool request; records what was proven."""
    pid, mdl = ai_providers.parse_route(route)
    chat = provider_trial(mgr, route, "chat", "probe")
    if chat["ok"]:
        mgr.record_verified(pid, mdl, streaming=True)
    mgr.forget_verified(pid, mdl, "tools")           # an old failure must not block the re-probe
    tool = provider_trial(mgr, route, "tool", "probe")
    if chat["ok"]:                                   # a dead route says nothing about tool support
        mgr.record_verified(pid, mdl, tools=tool["ok"])
    return {"route": route, "chat": chat, "tool": tool}


# ------------------------------------------------------------------ Antigravity

def _agy_rules() -> str:
    return "You are a concise assistant. Answer directly in one sentence. Do not use any tools."


def agy_cold_trial(model: str) -> dict:
    from . import agy_cli
    t0 = time.monotonic()
    first = {}
    ws = agy_cli.RUNS_DIR / uuid.uuid4().hex
    ws.mkdir(parents=True, exist_ok=True)
    s = None
    try:
        h = agy_cli.prepare_workspace(ws, _agy_rules(), tools=False)
        s = agy_cli.AgySession(h, model, prompt=CHAT_PROMPT, tools=False)
        s.start()
        res = agy_cli.consume_turn(s, on_token=lambda _t: first.setdefault("t", time.monotonic()))
        ok = bool(res.get("text")) and not res.get("gate_failure")
        return _row("antigravity", model or "agy default", "chat", "cold", t0, ok=ok,
                    ttft=int((first["t"] - t0) * 1000) if "t" in first else None,
                    error=None if ok else (res.get("gate_failure") or "; ".join(res.get("errors") or []) or "no reply"))
    except Exception as e:
        return _row("antigravity", model or "agy default", "chat", "cold", t0, ok=False, error=str(e)[:160])
    finally:
        if s is not None:
            s.close()
        shutil.rmtree(ws, ignore_errors=True)


def agy_warm_trials(model: str, n: int) -> tuple[dict, list[dict]]:
    """One persistent session; returns (session-start row, per-turn rows)."""
    from . import agy_cli
    ws = agy_cli.RUNS_DIR / uuid.uuid4().hex
    ws.mkdir(parents=True, exist_ok=True)
    rows, s = [], None
    t0 = time.monotonic()
    try:
        h = agy_cli.prepare_workspace(ws, _agy_rules(), tools=False)
        s = agy_cli.AgySession(h, model, tools=False)
        s.start()
        start = _row("antigravity", model or "agy default", "session_start", "warm", t0, ok=s.alive())
        for _ in range(n):
            t1 = time.monotonic()
            first = {}
            s.reset_marker()
            s.send(CHAT_PROMPT)
            res = agy_cli.consume_turn(s, on_token=lambda _t, f=first: f.setdefault("t", time.monotonic()))
            ok = bool(res.get("text")) and not res.get("gate_failure")
            rows.append(_row("antigravity", model or "agy default", "chat", "warm", t1, ok=ok,
                             ttft=int((first["t"] - t1) * 1000) if "t" in first else None,
                             error=None if ok else (res.get("gate_failure") or "no reply")))
            if not s.alive():
                break
        return start, rows
    except Exception as e:
        return _row("antigravity", model or "agy default", "session_start", "warm", t0, ok=False,
                    error=str(e)[:160]), rows
    finally:
        if s is not None:
            s.close()
        shutil.rmtree(ws, ignore_errors=True)


# ------------------------------------------------------------------ run + summarize

def summarize(rows: list[dict]) -> list[dict]:
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((r["engine"], r["route"], r["kind"], r["phase"]), []).append(r)
    out = []
    for (eng, route, kind, phase), rs in groups.items():
        ok = [r for r in rs if r["ok"]]
        out.append({"engine": eng, "route": route, "kind": kind, "phase": phase, "trials": len(rs),
                    "success_rate": round(len(ok) / len(rs), 3),
                    "ttft_median_ms": ai_providers._pct([r["ttft_ms"] for r in ok], 0.5),
                    "ttft_p95_ms": ai_providers._pct([r["ttft_ms"] for r in ok], 0.95),
                    "total_median_ms": ai_providers._pct([r["total_ms"] for r in ok], 0.5),
                    "total_p95_ms": ai_providers._pct([r["total_ms"] for r in ok], 0.95),
                    "failovers": sum(int(r.get("failovers") or 0) for r in rs),
                    "upstreams": sorted({str(r["upstream"]) for r in ok if r.get("upstream")}),
                    "failures": sorted({str(r["error"]) for r in rs if r.get("error")})[:5]})
    return out


def bench(*, routes: list[str], trials: int = 5, agy: bool = True, tools: bool = True, log=print) -> dict:
    rows: list[dict] = []
    mgr = ai_providers.manager()
    for route in routes:
        for i in range(trials):
            for kind in (("chat", "tool") if tools else ("chat",)):
                r = provider_trial(mgr, route, kind, "cold" if i == 0 else "warm")
                rows.append(r)
                log(f"  {route:22} {kind:4} {r['phase']:4} {'ok ' if r['ok'] else 'ERR'} "
                    f"ttft={r['ttft_ms']} total={r['total_ms']} {r['upstream'] or r['error'] or ''}")
    if agy:
        from . import agy_cli
        if not agy_cli.command():
            log("  antigravity: not installed - skipped")
        else:
            model = str(agy_cli.cfg().get("model") or "")
            for _ in range(trials):
                r = agy_cold_trial(model)
                rows.append(r)
                log(f"  antigravity cold {'ok ' if r['ok'] else 'ERR'} ttft={r['ttft_ms']} total={r['total_ms']} {r['error'] or ''}")
            start, warm = agy_warm_trials(model, trials)
            rows += [start, *warm]
            log(f"  antigravity session start {start['total_ms']} ms")
            for r in warm:
                log(f"  antigravity warm {'ok ' if r['ok'] else 'ERR'} ttft={r['ttft_ms']} total={r['total_ms']}")
    res = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "trials": trials, "routes": routes,
           "privacy": ai_providers.cfg().get("privacy"), "summary": summarize(rows), "rows": rows}
    out = conf.DATA_DIR / "ai" / f"bench-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    res["file"] = str(out)
    return res
