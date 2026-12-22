"""The Antigravity brain: Helios's conversational turns run on Google's official Antigravity CLI
(`agy`), signed in with the user's Google account ([brain].engine = "antigravity").

A drop-in for brain.Brain: it inherits run_turn / steering / new_conversation / set_session, the
watchdog and tree-kill, and replaces only the turn. The live chat keeps ONE persistent
`agy --input-format stream-json` session (agy's startup is ~10s, so a warm session keeps voice
replies fast); background turns (routines, Telegram-held chats) use one-shot `agy -p` runs.
Tool calls are gated by hooks/agy_pretool.py — the same Helios policy as the Claude brain.
"""

from __future__ import annotations

import hashlib
import threading
import time

from . import agents, agy_cli, conf, db, memory, router
from .brain import Brain


class AntigravityBrain(Brain):
    def __init__(self, emit, perms=None):
        super().__init__(emit, perms)
        self._session: agy_cli.AgySession | None = None
        self._session_key: str | None = None
        self._last_in = 0          # input tokens of the last live turn (the conversation's size)
        self._sess_lock = threading.RLock()   # one session start at a time (warm-up vs a turn)
        self._carry = ""           # recap for the next turn after a between-turns context refresh

    def _recap(self, sid: str, n: int = 8) -> str:
        """The last few exchanges, short, to carry into a fresh session when a conversation got big."""
        try:
            msgs = db.conversation_messages(sid)[-n:]
        except Exception:
            msgs = []
        if not msgs:
            return ""
        lines = [f"{'User' if m['role'] == 'user' else 'Helios'}: {str(m['content'])[:500]}" for m in msgs]
        return ("[Context carried over — the last messages of this conversation before a context refresh; "
                "continue naturally, don't mention the refresh unless asked]\n" + "\n".join(lines) + "\n\n---\n\n")

    # ------------------------------------------------------------------ context
    def _rules(self) -> str:
        """Session-level instructions (agy reads rules at session start)."""
        rules = self._persona
        try:
            tone = db.get_state("tone")
        except Exception:
            tone = None
        if tone:
            rules += f"\n\nCURRENT TONE (the user adjusted this on the fly): {tone}"
        rules += "\n\n" + agents.orchestrator_brief()
        rules += "\n\n" + agy_cli.engine_note(sorted(agy_cli.mcp_servers()))
        return rules

    def _with_memory(self, prompt: str) -> str:
        """Per-turn memory digest, capped: it becomes part of the conversation history, so a big
        digest every turn would burn the account's quota."""
        cap = int(agy_cli.cfg().get("digest_chars", 4000) or 0)
        digest = memory.build_digest(prompt) if cap else ""
        if len(digest) > cap:
            digest = digest[:cap] + "\n…(memory truncated)"
        body = agy_cli.neutralize(prompt)
        if not digest:
            return body
        return f"<helios_memory>\n{agy_cli.neutralize(digest)}\n</helios_memory>\n\n{body}"

    # ------------------------------------------------------------------ session lifecycle
    def _close_session(self) -> None:
        s, self._session, self._session_key = self._session, None, None
        if s is not None:
            s.close()

    def _ensure_session(self, model: str, resume: str | None) -> agy_cli.AgySession:
        with self._sess_lock:
            return self._ensure_session_locked(model, resume)

    def _ensure_session_locked(self, model: str, resume: str | None) -> agy_cli.AgySession:
        rules = self._rules()
        key = hashlib.sha256(f"{model}\n{rules}".encode("utf-8")).hexdigest()
        s = self._session
        if s is not None and s.alive() and self._session_key == key and \
                (s.conversation_id == resume or (resume is None and s.primed)):
            # strict: never reuse another chat's session (a primed one has an id but no chat yet)
            return s
        self._close_session()
        handle = agy_cli.prepare_workspace(agy_cli.WORKSPACE, rules)
        s = agy_cli.AgySession(handle, model, resume=resume, sink_file=agy_cli.SINK_FILE)
        s.start()
        self._session, self._session_key = s, key
        conf.log("brain", f"agy session started model={model or 'default'} resume={resume}")
        return s

    def warm(self) -> None:
        """Start the live agy session in the background (app boot) so the first voice turn doesn't
        pay agy's cold start. Skips if a turn is already running. Never takes the turn lock: a message
        sent while this runs must wait a moment for the session, not be refused as "busy"."""
        if not agy_cli.command():
            return
        try:
            with self._sess_lock:
                if self.busy():
                    return
                s = self._ensure_session(agy_cli.model_for("fixed"), self.session_id)
                # Fresh chats only: a resumed one would get the warm-up message in its history.
                if agy_cli.cfg().get("prime", True) and self.session_id is None and \
                        not s.primed and s.conversation_id is None:
                    ok = agy_cli.prime(s)
                    conf.log("brain", f"agy session {'primed' if ok else 'could not be primed'}")
        except Exception as e:
            conf.log("brain", f"agy warm-up failed: {e}")

    def _rewarm(self) -> None:
        """Replace a session we just closed, in the background. A cold agy start costs ~25 s (measured
        2026-12-23) against ~5 s for a warm reply, so the user should never be the one waiting for it."""
        def run():
            for _ in range(50):            # called at the end of a turn: let it release the turn lock
                if not self.busy():
                    break
                time.sleep(0.1)
            self.warm()
        threading.Thread(target=run, daemon=True, name="agy-rewarm").start()

    def new_conversation(self) -> None:
        self._close_session()
        self._last_in, self._carry = 0, ""
        super().new_conversation()
        self._rewarm()

    def set_session(self, sid: str | None) -> None:
        self._close_session()
        self._last_in, self._carry = 0, ""
        super().set_session(sid)
        self._rewarm()

    def panic(self) -> None:
        self._close_session()   # also stops background commands agy left running between turns
        super().panic()

    # ------------------------------------------------------------------ the turn
    def _turn(self, message: str, record: bool = True, _retry: bool = False,
              interactive: bool = True, perm_sink: str = "", session_hold: dict | None = None):
        if not agy_cli.command():
            self.emit("error", "The Antigravity CLI (agy) isn't installed or configured, sir. "
                               "See HELIOS_SETUP.md.")
            self.emit("done", {"text": ""})
            return ""
        route = router.choose_model(message)
        live_model = agy_cli.model_for("fixed")            # the persistent session's model
        model = live_model if interactive else agy_cli.model_for(route["tier"], route["model"])
        self.emit("model", {"model": model or "agy default", "tier": route["tier"],
                            "reason": route["reason"]})
        prompt = route["message"].strip()
        if not prompt:
            self.emit("done", {"text": ""})
            return ""
        prompt = self._with_memory(prompt)

        resume = self.session_id if interactive else (session_hold or {}).get("id")
        # A long conversation re-sends its whole history every turn (we measured 250-300k input tokens
        # per reply), which makes every answer slow. Past the threshold, continue in a fresh session
        # that carries a short recap instead. Normally that already happened right after the previous
        # reply (see the end of this method); this is the fallback.
        if interactive and not resume and self._carry:
            prompt = self._carry + prompt
        rotate_at = int(agy_cli.cfg().get("rotate_context_tokens", 120000) or 0)
        if interactive and resume and rotate_at and self._last_in >= rotate_at and not _retry:
            conf.log("brain", f"context {self._last_in} tokens >= {rotate_at}: fresh session with a recap")
            self.emit("status", "Long conversation — refreshing my context (with a recap) to keep replies fast.")
            prompt = self._recap(resume) + prompt
            self._close_session()
            self.session_id, resume, self._last_in = None, None, 0
        timeout = int(conf.SETTINGS.get("claude", {}).get("turn_timeout", 600))
        conf.log("brain", f"agy turn interactive={interactive} resume={resume}")
        on_token = lambda t: self.emit("token", t)
        on_tool = lambda n: self.emit("tool", {"name": n})
        # Live chat: each tool step with WHAT it's doing (path / command / query), and again when done,
        # so the activity row can expand to show it and tick when finished.
        on_tool_info = lambda d: self.emit("tool", d)      # noqa: E731

        if interactive:
            try:
                agy_cli.SINK_FILE.parent.mkdir(parents=True, exist_ok=True)
                agy_cli.SINK_FILE.write_text(perm_sink or "", encoding="utf-8")
                session = self._ensure_session(live_model, resume)
                session.primed = False
            except Exception as e:
                self.emit("error", f"Couldn't start the Antigravity CLI: {e}")
                self.emit("done", {"text": ""})
                return ""
            with self._proc_lock:
                self.proc = session.proc       # panic / steering / watchdog kill this session
            watchdog = threading.Timer(timeout, self._close_session)
            watchdog.start()
            t_start = time.monotonic()
            try:
                session.reset_marker()
                session.send(prompt)
                res = agy_cli.consume_turn(session, on_token=on_token, on_tool_info=on_tool_info)
            except (BrokenPipeError, OSError, ValueError) as e:
                res = {"text": "", "errors": [f"session error: {e}"], "gate_failure": None,
                       "conversation_id": session.conversation_id, "status": None,
                       "usage": {}, "tools": []}
            finally:
                watchdog.cancel()
            stderr = session.stderr_text() if not session.alive() else ""
            if res.get("gate_failure") or not session.alive():
                self._close_session()
            if live_model and not _retry and not res["text"] and agy_cli.model_rejected(live_model, res):
                self._close_session()
                self.emit("status", f"Antigravity no longer offers {live_model}; using its default model.")
                return self._turn(message, record, _retry=True, interactive=interactive,
                                  perm_sink=perm_sink, session_hold=session_hold)
            # A stale --conversation id: the session dies within seconds, before doing anything.
            # Start fresh once. NEVER after a turn that ran tools or hit the watchdog — that would
            # silently repeat the whole request (it once ran a 10-minute business search twice).
            quick_death = (time.monotonic() - t_start) < 45 and not res.get("tools")
            if resume and not _retry and not res["text"] and not res.get("gate_failure") \
                    and not self._aborted and res.get("status") is None and quick_death:
                conf.log("brain", "agy: resume failed; retrying with a fresh conversation")
                self.session_id = None
                with self._proc_lock:
                    self.proc = None
                return self._turn(message, record, _retry=True, interactive=interactive,
                                  perm_sink=perm_sink, session_hold=session_hold)
            self.session_id = res.get("conversation_id") or self.session_id
            if not res["text"] and (time.monotonic() - t_start) >= timeout - 2:
                res.setdefault("errors", []).append(
                    f"That took longer than {timeout // 60} minutes, so I stopped it, sir. Long jobs like a "
                    "business search now run in the background — ask again and I'll start it that way.")
        else:
            def register(p):
                with self._proc_lock:
                    self.proc = p

            res = agy_cli.run_once(prompt, self._rules(), model=model, resume=resume,
                                   extra_env={"HELIOS_PERM_SINK": perm_sink} if perm_sink else None,
                                   timeout=timeout, label="background turn", register=register)
            stderr = ""
            if session_hold is not None and res.get("conversation_id"):
                session_hold["id"] = res["conversation_id"]
            for t in res.get("tools", []):
                on_tool(t)
            if res.get("text"):
                on_token(res["text"])

        final_text = res.get("text") or ""
        if res.get("gate_failure"):
            conf.log("brain", f"agy: permission gate failure ({res['gate_failure']}) — turn killed")
            self.emit("error", "I stopped that turn, sir: Helios's permission gate "
                               f"{'did not load' if res['gate_failure'] == 'marker' else 'was modified'}"
                               " in the Antigravity agent, so tools would have run unchecked.")
        elif not final_text and not self._aborted:
            detail = " ".join(res.get("errors") or []) or stderr[-500:].strip()
            if agy_cli.looks_unauthenticated(detail):
                self.emit("error", "The Antigravity CLI isn't signed in, sir. Open a terminal, "
                                   "run `agy`, and sign in with Google.")
            else:
                self.emit("error", detail or "No response from the Antigravity agent.")

        if interactive:
            self.emit("usage", {"model": model or "agy default", "tier": route["tier"],
                                "tools": res.get("tools", []), **(res.get("usage") or {})})
            from . import usage
            u = res.get("usage") or {}
            usage.record("chat", u.get("in"), u.get("out"))
            self._last_in = int(u.get("in") or 0)
        self.emit("done", {"text": final_text})

        if self._aborted:
            return final_text
        sid = self.session_id if interactive else (session_hold or {}).get("id")
        if interactive and final_text:
            if agy_cli.cfg().get("memory_writeback", False):
                light = conf.router_cfg().get("light", "haiku")
                threading.Thread(target=self._writeback, args=(message, final_text, light),
                                 daemon=True).start()
            else:   # no extra agy run: just keep the day's log (Night Mode distills it later)
                threading.Thread(target=memory.log_exchange, args=(message, final_text),
                                 daemon=True).start()
            if any(str(t).startswith("mcp__computer__") for t in res.get("tools", [])):
                threading.Thread(target=memory.save_recipe, args=(message, res["tools"]),
                                 daemon=True).start()
        if record and interactive and sid:
            try:
                db.upsert_conversation(sid, title=message.strip()[:60])
                db.add_message(sid, "user", message)
                db.add_message(sid, "assistant", final_text or "")
            except Exception as e:  # pragma: no cover
                conf.log("brain", f"history persist failed: {e}")
        if interactive and final_text:
            self._carry = ""
            if rotate_at and self._last_in >= rotate_at and sid:
                conf.log("brain", f"context {self._last_in} tokens >= {rotate_at}: refreshing between turns")
                self._carry = self._recap(sid)
                self._close_session()
                self.session_id, self._last_in = None, 0
                self._rewarm()
        return final_text
