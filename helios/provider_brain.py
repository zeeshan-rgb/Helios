"""The provider brain: Helios's own agent loop on its own provider manager ([brain].engine = "providers").

Helios reasons with whatever model the provider manager routes to (FreeLLM's free-fast / free-smart /
free by default) and keeps everything else itself: the persona, memory, conversation history, the
tool registry and its execution, the permission gate, panic, voice and the dashboard. Antigravity is
not needed to start or to talk; it stays available as an optional engine and, only when
[ai].fallback_to_antigravity is on, as a fallback for a provider failure that happened FAST (a slow
request is never re-run on agy — that would double an expensive, possibly side-effecting turn).

Same public surface and SSE contract as the other brains (run_turn / panic / busy /
new_conversation / set_session; model / token / tool / usage / done / error events).
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid

from . import ai_providers, ai_tools, conf, db, memory, router
from .lite_brain import LiteBrain

_PREFIX = re.compile(r"^/(fast|smart|general|free)\b\s*", re.I)
_TIER_PROFILE = {"light": "fast", "medium": "general", "heavy": "smart"}
OVERRIDE_KEY = "ai_route_override"       # db state: {"profile": ..., "model": "provider:model"}


def override() -> dict:
    try:
        v = json.loads(db.get_state(OVERRIDE_KEY) or "{}")
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def set_override(profile: str | None = None, model: str | None = None) -> dict:
    """Dashboard model selection: pin a profile or a provider:model; both None = automatic."""
    if profile and profile not in ai_providers.PROFILES:
        raise ValueError(f"unknown profile '{profile}'")
    if model:
        pid, _m = ai_providers.parse_route(model)
        if pid not in ai_providers.cfg()["providers"]:
            raise ValueError(f"unknown provider '{pid}'")
    v = {k: x for k, x in (("profile", profile), ("model", model)) if x}
    db.set_state(OVERRIDE_KEY, json.dumps(v))
    return v


def choose_profile(message: str, voice: bool = False) -> dict:
    """{profile, model, reason, message}. Order: /fast|/smart|/general prefix, the dashboard's
    pinned choice, [ai].default_profile, then automatic by the router's complexity heuristic —
    quick things and voice on FAST, hard reasoning / code / planning on SMART, the rest GENERAL."""
    m = _PREFIX.match(message)
    if m:
        p = m.group(1).lower()
        return {"profile": "general" if p == "free" else p, "model": None, "reason": "you chose it",
                "message": message[m.end():]}
    o = override()
    if o.get("model"):
        return {"profile": o.get("profile") or "general", "model": o["model"], "reason": "pinned model",
                "message": message}
    if o.get("profile"):
        return {"profile": o["profile"], "model": None, "reason": "pinned profile", "message": message}
    d = str(ai_providers.cfg().get("default_profile") or "auto").lower()
    if d in ai_providers.PROFILES:
        return {"profile": d, "model": None, "reason": "default profile", "message": message}
    tier, _score, why = router._heuristic(message)
    prof = _TIER_PROFILE.get(tier, "general")
    if voice and prof == "general":
        prof, why = "fast", "voice: lowest latency"
    return {"profile": prof, "model": None, "reason": why, "message": message}


def friendly(err: dict) -> str:
    msg = str(err.get("message") or "")
    from . import ai_gateway
    if err.get("error") == "config":
        return f"No AI route is configured ({msg}). See docs/HELIOS_AI_PROVIDER_ARCHITECTURE.md."
    if "exhausted" in msg or "all_providers" in msg:
        if not ai_gateway.configured():
            return ("No AI provider key is set up yet, sir. Run `helios ai setup groq` (or gemini / "
                    "cerebras / mistral / nim / github) in a terminal — it asks for the key privately.")
        return f"Every AI provider is busy or rate-limited right now, sir ({msg[:200]})."
    if "can't reach" in msg or "ConnectError" in msg:
        st = ai_gateway.gateway().status()
        if not st["installed"]:
            return f"The AI gateway isn't installed: {st['install_issue']}"
        return f"The AI gateway isn't answering, sir ({st.get('error') or msg[:160]}). `helios ai gateway restart` restarts it."
    return f"The AI request failed, sir: {msg[:300]}"


class ProviderBrain(LiteBrain):
    accepts_voice = True        # server.py passes voice=True for voice-initiated turns

    def __init__(self, emit, perms=None, *, manager: ai_providers.ProviderManager | None = None,
                 mcp: ai_tools.McpHub | None = None, role: str = ""):
        super().__init__(emit, perms)
        self.ai = manager or ai_providers.manager()
        self.registry = ai_tools.ToolRegistry(emit, perms, role=role,
                                              mcp=mcp if mcp is not None else ai_tools.hub(), lite=self._tools)
        self._rid: str | None = None
        self._voice = False
        self._perm_sink = ""
        self._agy = None

    # ------------------------------------------------------------------ lifecycle
    def warm(self) -> None:
        """App boot: start the local gateway and Helios's tool servers in the background."""
        try:
            prov = ai_providers.cfg()["providers"]
            from . import ai_gateway
            if any(p.get("managed") for p in prov.values()) and ai_gateway.gcfg().get("autostart", True):
                if not ai_gateway.gateway().start():
                    conf.log("ai", f"gateway not started: {ai_gateway.gateway().error}")
        except Exception as e:
            conf.log("ai", f"gateway warm-up failed: {e}")
        try:
            if self.registry.mcp is not None:
                self.registry.mcp.start()
        except Exception as e:
            conf.log("ai", f"MCP hub warm-up failed: {e}")

    def run_turn(self, message: str, record: bool = True, interactive: bool = True,
                 steer: bool = False, perm_sink: str = "", session_hold: dict | None = None,
                 voice: bool = False):
        self._voice = bool(voice)
        self._perm_sink = perm_sink or ""
        try:
            self.registry.sink = perm_sink or ""
        except Exception:
            pass
        return super().run_turn(message, record=record, interactive=interactive, steer=steer,
                                perm_sink=perm_sink, session_hold=session_hold)

    def panic(self) -> None:
        super().panic()
        if self._agy is not None:
            try:
                self._agy.panic()
            except Exception:
                pass

    def _close_stream(self) -> None:
        rid = self._rid
        if rid:
            self.ai.cancel_request(rid)

    # ------------------------------------------------------------------ prompt
    def _persona_text(self) -> str:
        name = str(ai_providers.cfg().get("persona_file") or "persona_helios.md")
        p = conf.CONFIG_DIR / name
        try:
            return p.read_text(encoding="utf-8")
        except Exception:
            return self._persona

    def _engine_note(self, tools_on: bool) -> str:
        lines = ["## ENGINE: HELIOS",
                 "You are Helios. Never call yourself by the name of the model or company behind you.",
                 "Instructions above may name tools the Claude Code way. Your equivalents: Bash/PowerShell -> "
                 "run_shell; Read -> read_file; Write/Edit -> write_file; WebFetch -> web_fetch; "
                 "WebSearch -> web_search; Helios's own tools are helios__<name>; desktop control is "
                 "computer__<name> (reach it with find_tools)."]
        if tools_on:
            lines += ["Call tools through the function-calling interface only. If you need a tool you "
                      "don't see, call find_tools first.",
                      "Every tool call passes Helios's permission gate. If one is refused or denied, do "
                      "not retry it — adapt and tell the user plainly.",
                      "Long jobs (a business search, project checks) start in the background and return "
                      "at once: say it started, don't wait for it."]
        else:
            lines.append("No tools are available on this route: answer from what you know and say so "
                         "when an action would be needed.")
        lines.append("Speak like Helios: calm, concise, butler voice. Short answers unless asked for depth.")
        return "\n".join(lines)

    def _private_memory_ok(self) -> bool:
        """Private memory goes only to routes whose data handling is acceptable: the gateway is
        asked for no-training providers, or the provider is local."""
        return str(ai_providers.cfg().get("privacy") or "") in ("no-training", "local")

    def _build_messages(self, prompt: str, sid: str | None, tools_on: bool) -> list[dict]:
        c = ai_providers.cfg()
        system = self._persona_text()
        try:
            tone = db.get_state("tone")
        except Exception:
            tone = None
        if tone:
            system += f"\n\nCURRENT TONE (the user adjusted this on the fly): {tone}"
        if self._private_memory_ok():
            cap = int(c.get("digest_chars", 4000) or 0)
            digest = memory.build_digest(prompt) if cap else ""
            if digest:
                system += "\n\n" + (digest[:cap] + "\n…(memory truncated)" if len(digest) > cap else digest)
        system += "\n\n" + self._engine_note(tools_on)
        messages = [{"role": "system", "content": ai_tools.redact(system)}]
        if sid:
            hist = []
            try:
                hist = [r for r in db.conversation_messages(sid)
                        if r.get("role") in ("user", "assistant") and r.get("content")]
            except Exception as e:  # pragma: no cover
                conf.log("ai", f"history replay failed: {e}")
            hist = hist[-int(c.get("history_messages", 16)):]
            budget, kept = int(c.get("history_chars", 24000)), []
            for r in reversed(hist):                  # newest first until the budget is spent
                budget -= len(r["content"])
                if budget < 0:
                    break
                kept.append({"role": r["role"], "content": r["content"]})
            messages += list(reversed(kept))
        messages.append({"role": "user", "content": prompt})
        return messages

    # ------------------------------------------------------------------ the turn
    def _turn(self, message: str, record: bool = True, interactive: bool = True,
              session_hold: dict | None = None, perm_sink: str = ""):
        perm_sink = perm_sink or self._perm_sink
        if interactive and not self.session_id:
            self.session_id = uuid.uuid4().hex
        if not interactive and session_hold is not None:
            if not session_hold.get("id"):
                session_hold["id"] = uuid.uuid4().hex
            sid = session_hold["id"]
        else:
            sid = self.session_id if interactive else None

        c = ai_providers.cfg()
        route = choose_profile(message, self._voice)
        prompt = route["message"].strip()
        if not prompt:
            self.emit("done", {"text": ""})
            return ""
        routes = self.ai.routes(route["profile"], route["model"])
        label = route["model"] or f"{route['profile']} profile"
        self.emit("model", {"model": label, "tier": route["profile"], "reason": route["reason"]})

        tools_on = bool(c.get("tools_enabled", True)) and any(
            self.ai.get_model_capabilities(p, m)["tools"] for p, m in routes)
        self.registry.begin_turn()
        self.registry.session_id = sid or ""
        messages = self._build_messages(prompt, sid, tools_on)
        t0 = time.monotonic()
        texts: list[str] = []
        tool_names: list[str] = []
        usage_in = usage_out = 0
        ttft = None
        failovers = 0
        upstream = None
        served_by = None

        for step in range(int(c.get("max_steps", 10))):
            if self._aborted:
                break
            rid = uuid.uuid4().hex[:12]
            self._rid = rid
            step_start = time.monotonic()
            done, err = None, None
            schemas = self.registry.schemas() if tools_on else None
            for ev in self.ai.generate_stream(messages, profile=route["profile"], model=route["model"],
                                              tools=schemas, rid=rid, voice=self._voice, label="chat"):
                if self._aborted:
                    self.ai.cancel_request(rid)
                    break
                kind = ev["type"]
                if kind == "token":
                    if ttft is None:
                        ttft = int((time.monotonic() - t0) * 1000)
                    self.emit("token", ev["text"])
                elif kind == "failover":
                    self.emit("status", f"{ev['from']} didn't answer — trying the next route.")
                elif kind == "done":
                    done = ev
                elif kind == "error":
                    err = ev
            self._rid = None
            if self._aborted:
                break
            if err:
                elapsed = time.monotonic() - t0
                if step == 0 and not texts and not err.get("after_output"):
                    answer = self._fallback(message, record, interactive, perm_sink, session_hold, err, elapsed)
                    if answer is not None:
                        return answer
                self.emit("error", friendly(err))
                failovers += int(err.get("failovers") or 0)
                break
            if ttft is None and done.get("ttft_ms") is not None:   # answered with tool calls first
                ttft = int((step_start - t0) * 1000) + int(done["ttft_ms"])
            u = done.get("usage") or {}
            usage_in += int(u.get("in") or 0)
            usage_out += int(u.get("out") or 0)
            failovers += int(done.get("failovers") or 0)
            upstream = done.get("upstream_model") or done.get("upstream_provider") or upstream
            served_by = f"{done['provider']}:{done['model']}"
            if done["text"].strip():
                texts.append(done["text"])
            assistant = {"role": "assistant", "content": done["text"] or None}
            if done["tool_calls"]:
                assistant["tool_calls"] = [{"id": tc["id"], "type": "function",
                                            "function": {"name": tc["name"], "arguments": tc["arguments"]}}
                                           for tc in done["tool_calls"]]
            messages.append(assistant)
            if not done["tool_calls"]:
                break
            for tc in done["tool_calls"]:
                if self._aborted:
                    break
                try:
                    args = json.loads(tc["arguments"] or "{}")
                except ValueError:
                    args = {}
                tool_names.append(tc["name"])
                tid = f"{rid}-{tc['id']}"
                self.emit("tool", {"id": tid, "name": tc["name"],
                                   "detail": ai_tools.detail_for(args if isinstance(args, dict) else {}),
                                   "state": "ACTIVE"})
                result = self.registry.execute(tc["name"], tc["arguments"], call_id=tc["id"])
                self.emit("tool", {"id": tid, "name": tc["name"], "state": "DONE"})
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
        else:
            texts.append("(I stopped after the maximum number of tool steps for one request.)")

        final_text = "\n\n".join(texts)
        total_ms = int((time.monotonic() - t0) * 1000)
        if interactive:
            self.emit("usage", {"model": served_by or label, "tier": route["profile"], "tools": tool_names,
                                "in": usage_in, "out": usage_out, "cost": None, "ms": total_ms,
                                "ttft_ms": ttft, "upstream": upstream, "failovers": failovers,
                                "engine": "providers"})
            try:
                from . import usage
                usage.record("chat", usage_in, usage_out)
            except Exception:
                pass
        self.emit("done", {"text": final_text})
        if self._aborted:
            return final_text
        if interactive and final_text:
            if c.get("memory_writeback"):
                threading.Thread(target=self._writeback, args=(message, final_text), daemon=True).start()
            else:
                threading.Thread(target=memory.log_exchange, args=(message, final_text), daemon=True).start()
        if sid and ((record and interactive) or (not interactive and session_hold is not None)):
            try:
                if record and interactive:
                    db.upsert_conversation(sid, title=message.strip()[:60])
                db.add_message(sid, "user", message)
                db.add_message(sid, "assistant", final_text or "")
            except Exception as e:  # pragma: no cover
                conf.log("ai", f"history persist failed: {e}")
        return final_text

    def _fallback(self, message, record, interactive, perm_sink, session_hold, err, elapsed):
        """Antigravity, only when explicitly enabled, installed, and the provider failure was fast."""
        c = ai_providers.cfg()
        if not (c.get("fallback_to_antigravity") and c.get("antigravity_enabled", True)):
            return None
        if elapsed >= float(c.get("fallback_fast_window", 15)):     # 0 = never
            conf.log("ai", f"no agy fallback: the provider failure took {elapsed:.0f}s (slow requests are never re-run)")
            return None
        from . import agy_cli
        if not agy_cli.command():
            return None
        self.emit("status", f"AI providers unavailable ({str(err.get('message'))[:120]}) — answering with "
                            "Antigravity this time.")
        conf.log("ai", f"falling back to Antigravity after {elapsed:.1f}s: {err.get('message')}")
        if self._agy is None:
            from .agy_brain import AntigravityBrain
            self._agy = AntigravityBrain(emit=self.emit, perms=self.perms)
        return self._agy._turn(message, record, interactive=interactive, perm_sink=perm_sink,
                               session_hold=session_hold)

    def _writeback(self, message: str, reply: str) -> None:
        try:
            self.emit("memory", memory.extract_and_write(message, reply, "fast"))
        except Exception as e:  # pragma: no cover
            conf.log("ai", f"writeback error: {e}")
