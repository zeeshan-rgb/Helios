"""One status snapshot + the owner's actions for Helios's AI providers, shared by the dashboard
(server /ai/status, /ai/action) and the CLI (`helios ai ...`).

Everything shown is either Helios's own measurement (its request log) or copied verbatim from what
the gateway reports. No quota, remaining credit or reset time is ever estimated: free providers
don't publish them reliably, so the dashboard says "not reported" instead.
No key is ever included — only whether one is configured.
"""

from __future__ import annotations

from . import ai_gateway, ai_providers, conf

ENGINES = ("providers", "antigravity", "claude", "gemini", "lite")


def antigravity() -> dict:
    from . import agy_cli
    c = ai_providers.cfg()
    cmd = agy_cli.command()
    return {"installed": bool(cmd), "enabled": bool(c.get("antigravity_enabled", True)),
            "fallback": bool(c.get("fallback_to_antigravity")),
            "fallback_fast_window_s": c.get("fallback_fast_window"),
            "is_engine": conf.brain_engine() == "antigravity"}


def _last_turn() -> dict | None:
    """The most recent chat turn's route, from Helios's own request log (not from the model)."""
    for r in reversed(ai_providers.manager().stats.rows()):
        if r.get("label") == "chat":
            return {"route": f"{r.get('provider')}:{r.get('model')}",
                    **{k: r.get(k) for k in ("ts", "voice", "upstream_provider", "upstream_model", "ok", "error",
                                             "ttft_ms", "total_ms", "failovers")}}
    return None


def snapshot(check: bool = False) -> dict:
    """Everything the AI Provider panel shows. `check` = probe the providers now (a few seconds)."""
    from .provider_brain import override
    engine = conf.brain_engine()
    gw = ai_gateway.gateway().status()
    out = {"engine": engine, "engines": list(ENGINES), "override": override(),
           "default_profile": ai_providers.cfg().get("default_profile"),
           "gateway": gw, "antigravity": antigravity(),
           "providers_supported": sorted(ai_gateway.PROVIDER_KEYS),
           "provider_privacy": {p: {"verdict": v[0], "why": v[1], "source": v[2],
                                    "checked": ai_gateway.PRIVACY_CHECKED,
                                    "allowed": p in ai_gateway.allowed_providers()}
                                for p, v in ai_gateway.PRIVACY.items()},
           "signup": ai_gateway.SIGNUP, "last_turn": _last_turn(),
           "quota_note": ("Upstream quotas, remaining credits and reset times are not reported by the free "
                          "providers through the gateway, so Helios does not show any. The numbers here are "
                          "Helios's own request tracking.")}
    try:
        out.update(ai_providers.manager().get_provider_status(check=check and (gw["healthy"] or engine == "providers")))
    except Exception as e:                       # never break the dashboard
        out["status_error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def act(body: dict) -> dict:
    """The owner's dashboard actions (token + origin checked by the server before this runs)."""
    from .provider_brain import override, set_override
    a = str(body.get("action") or "")
    if a == "override":
        prof = body.get("profile") or None
        set_override(profile=None if prof == "auto" else prof, model=body.get("model") or None)
        return {"ok": True, "override": override()}
    if a == "gateway":
        op = str(body.get("op") or "")
        g = ai_gateway.gateway()
        if op == "start":
            return {"ok": g.start(), "error": g.error}
        if op == "stop":
            g.stop()
            return {"ok": True}
        if op == "restart":
            return {"ok": g.restart(), "error": g.error}
        raise ValueError("op must be start | stop | restart")
    if a == "check":
        return {"ok": True, "health": ai_providers.manager().health_check()}
    if a == "antigravity":
        changes = {}
        if "enabled" in body:
            changes["ai.antigravity_enabled"] = bool(body["enabled"])
        if "fallback" in body:
            changes["ai.fallback_to_antigravity"] = bool(body["fallback"])
        if not changes:
            raise ValueError("nothing to change")
        conf.update_settings(changes)
        return {"ok": True, "antigravity": antigravity()}
    if a == "default_profile":
        p = str(body.get("profile") or "")
        if p not in ("auto", "fast", "smart", "general"):
            raise ValueError("profile must be auto | fast | smart | general")
        conf.update_settings({"ai.default_profile": p})
        return {"ok": True}
    if a == "engine":
        e = str(body.get("engine") or "")
        if e not in ENGINES:
            raise ValueError("unknown engine")
        conf.update_settings({"brain.engine": e})
        return {"ok": True, "restart_needed": True}
    raise ValueError("unknown action")
