"""Helios's own AI provider manager — model access that does not depend on the Antigravity CLI.

Every provider is an OpenAI-compatible endpoint: the local FreeLLM gateway (which itself fails over
across Groq / Gemini / Mistral / NIM / GitHub Models / Cloudflare / Ollama), or a direct provider
configured in [ai.providers]. Helios asks for a logical PROFILE — fast / smart / general — and the
manager walks that profile's route list:

* streaming over SSE (httpx), with a first-token watchdog and a total deadline;
* failover to the next route ONLY while nothing has been shown or decided yet — once a token or a
  tool call has arrived, an error ends the turn instead (no duplicated output, no duplicated side
  effects: tool calls are executed by Helios after a stream completes, never during);
* bounded retries for connection errors, a cooldown for a provider that failed or rate-limited;
* cancellation (panic / an abandoned request closes the HTTP stream);
* request tracking + latency stats (time to first token, total, success, failover) — metadata
  only, never prompt or reply text.

Antigravity is not a chat-completion provider (it is a whole agent); the brain falls back to it
only when [ai].fallback_to_antigravity is on — see provider_brain.py.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections import deque
from pathlib import Path

import httpx

from . import conf

PROFILES = ("fast", "smart", "general")

DEFAULTS: dict = {
    "default_profile": "auto",       # auto = per message (router tier), or fast | smart | general
    "privacy": "no-training",        # sent to FreeLLM: only providers that don't train on prompts
    "connect_timeout": 5,
    "first_token_timeout": 25,       # no token / tool call within this -> next route (nothing shown yet)
    "voice_first_token_timeout": 12,
    "request_timeout": 180,          # whole streamed reply
    "max_retries": 1,                # connection-error retries per route (0 for voice)
    "cooldown_seconds": 60,          # a provider that failed sits out this long
    "max_cooldown_seconds": 600,     # cap on a provider's Retry-After
    "fallback_to_antigravity": False,
    "fallback_fast_window": 15,      # only a failure faster than this may fall back to agy
    "antigravity_enabled": True,
    "profiles": {
        "fast": {"route": ["freellm:free-fast"]},
        "smart": {"route": ["freellm:free-smart"]},
        "general": {"route": ["freellm:free"]},
    },
    "providers": {
        "freellm": {"kind": "openai", "base_url": "http://127.0.0.1:3417/v1", "managed": True,
                    "privacy_header": True, "label": "FreeLLM gateway (local)"},
    },
    # What each model is KNOWN to support. FreeLLM's meta-models route tool requests only to
    # providers that support tools; a direct model not listed here is treated as tool-less.
    "capabilities": {
        "freellm:free": {"tools": True, "vision": True},
        "freellm:free-fast": {"tools": True, "vision": True},
        "freellm:free-smart": {"tools": True, "vision": True},
    },
}

STATS_FILE = conf.DATA_DIR / "ai" / "requests.jsonl"
VERIFIED_FILE = conf.DATA_DIR / "ai" / "capabilities.json"


def cfg() -> dict:
    """[ai] settings over DEFAULTS (tables merged one level deep)."""
    out = json.loads(json.dumps(DEFAULTS))
    user = conf.SETTINGS.get("ai", {})
    if isinstance(user, dict):
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                for kk, vv in v.items():
                    if isinstance(vv, dict) and isinstance(out[k].get(kk), dict):
                        out[k][kk].update(vv)
                    else:
                        out[k][kk] = vv
            else:
                out[k] = v
    return out


def parse_route(r: str) -> tuple[str, str]:
    """'freellm:free-fast' -> ('freellm', 'free-fast'). A bare model goes to the first provider."""
    if ":" in r:
        p, m = r.split(":", 1)
        return p.strip(), m.strip()
    return next(iter(cfg()["providers"]), "freellm"), r.strip()


class ProviderError(Exception):
    def __init__(self, kind: str, message: str, *, status: int | None = None,
                 retry_after: float | None = None, retryable: bool = False):
        super().__init__(message)
        self.kind, self.status, self.retry_after = kind, status, retry_after
        self.retryable = retryable        # only transient connect failures (timeouts), never "refused"


def _pct(values, q: float) -> int | None:
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    i = max(0, min(len(v) - 1, int(round(q * (len(v) - 1)))))
    return int(v[i])


class Stats:
    """Per-route request outcomes and latencies, persisted as metadata-only JSON lines."""

    def __init__(self, path: Path | None = STATS_FILE, keep: int = 300):
        self.path, self.keep = path, keep
        self._lock = threading.Lock()
        self._rows: deque = deque(maxlen=2000)
        if path and path.exists():
            try:
                for ln in path.read_text(encoding="utf-8").splitlines()[-2000:]:
                    self._rows.append(json.loads(ln))
            except Exception as e:
                conf.log("ai", f"stats load failed: {e}")

    def record(self, row: dict) -> None:
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **row}
        with self._lock:
            self._rows.append(row)
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
            except Exception as e:
                conf.log("ai", f"stats write failed: {e}")

    def rows(self) -> list[dict]:
        with self._lock:
            return list(self._rows)

    def summary(self, last: int | None = None) -> list[dict]:
        """One entry per provider:model — counts, success rate, median/p95 TTFT and total."""
        groups: dict[str, list[dict]] = {}
        for r in self.rows()[-(last or self.keep):]:
            groups.setdefault(f"{r.get('provider')}:{r.get('model')}", []).append(r)
        out = []
        for key, rs in groups.items():
            ok = [r for r in rs if r.get("ok")]
            out.append({
                "route": key, "requests": len(rs), "ok": len(ok),
                "success_rate": round(len(ok) / len(rs), 3) if rs else None,
                "timeouts": sum(1 for r in rs if r.get("error") == "timeout"),
                "rate_limited": sum(1 for r in rs if r.get("error") == "rate_limit"),
                "failovers": sum(int(r.get("failovers") or 0) for r in rs),
                "ttft_median_ms": _pct([r.get("ttft_ms") for r in ok], 0.5),
                "ttft_p95_ms": _pct([r.get("ttft_ms") for r in ok], 0.95),
                "total_median_ms": _pct([r.get("total_ms") for r in ok], 0.5),
                "total_p95_ms": _pct([r.get("total_ms") for r in ok], 0.95),
                "upstreams": sorted({str(r.get("upstream_provider")) for r in ok if r.get("upstream_provider")}),
                "last_error": next((r.get("message") for r in reversed(rs) if not r.get("ok")), None),
            })
        return sorted(out, key=lambda d: -d["requests"])


class ProviderManager:
    """Routes chat completions across the configured OpenAI-compatible providers."""

    def __init__(self, *, transport: httpx.BaseTransport | None = None, stats: Stats | None = None,
                 key_for=None):
        self._transport = transport
        self._key_for = key_for                 # tests: provider id -> key
        self.stats = stats if stats is not None else Stats()
        self._active: dict[str, dict] = {}      # rid -> {"resp", "cancelled", "reason"}
        self._cool: dict[str, tuple[float, str]] = {}   # provider -> (until monotonic, why)
        self._rate: dict[str, dict] = {}        # provider -> last 429 seen
        self._health: dict[str, dict] = {}
        self._runtime_caps: dict[str, dict] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ config
    def provider(self, pid: str) -> dict:
        p = cfg()["providers"].get(pid)
        if not isinstance(p, dict):
            raise ProviderError("config", f"unknown provider '{pid}'")
        return {"id": pid, **p}

    def api_key(self, pid: str) -> str:
        if self._key_for:
            return self._key_for(pid) or ""
        p = self.provider(pid)
        if p.get("managed"):
            from . import ai_gateway
            return ai_gateway.gateway_key()
        return str((conf.provider_cfg(pid) or {}).get("api_key") or "")

    def routes(self, profile: str | None = None, model: str | None = None) -> list[tuple[str, str]]:
        if model:
            return [parse_route(model)]
        prof = cfg()["profiles"].get(profile or "general") or cfg()["profiles"].get("general") or {}
        return [parse_route(r) for r in (prof.get("route") or [])]

    def get_model_capabilities(self, pid: str, model: str) -> dict:
        key = f"{pid}:{model}"
        caps = dict(cfg()["capabilities"].get(key) or {})
        verified = {}
        try:
            verified = json.loads(VERIFIED_FILE.read_text(encoding="utf-8")).get(key, {})
        except Exception:
            pass
        if "tools" in verified:                 # a live probe beats the declared capability
            caps["tools"] = verified["tools"]
        caps.update(self._runtime_caps.get(key, {}))
        return {"tools": bool(caps.get("tools")), "vision": bool(caps.get("vision")),
                "declared": key in cfg()["capabilities"], "verified": verified}

    def record_verified(self, pid: str, model: str, **facts) -> None:
        """Persist what a live probe proved (helios ai test): e.g. tools=True, streaming=True."""
        try:
            data = json.loads(VERIFIED_FILE.read_text(encoding="utf-8")) if VERIFIED_FILE.exists() else {}
        except Exception:
            data = {}
        data.setdefault(f"{pid}:{model}", {}).update({**facts, "at": time.strftime("%Y-%m-%d %H:%M")})
        VERIFIED_FILE.parent.mkdir(parents=True, exist_ok=True)
        VERIFIED_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def forget_verified(self, pid: str, model: str, *facts: str) -> None:
        """Drop earlier probe results (before re-probing, so an old failure can't block the probe)."""
        try:
            data = json.loads(VERIFIED_FILE.read_text(encoding="utf-8"))
        except Exception:
            return
        for f in facts:
            data.get(f"{pid}:{model}", {}).pop(f, None)
        VERIFIED_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def cooling(self, pid: str) -> float:
        until, _ = self._cool.get(pid, (0.0, ""))
        return max(0.0, until - time.monotonic())

    def _cooldown(self, pid: str, seconds: float, why: str) -> None:
        c = cfg()
        seconds = max(1.0, min(float(seconds), float(c["max_cooldown_seconds"])))
        self._cool[pid] = (time.monotonic() + seconds, why)
        conf.log("ai", f"{pid} cooling down {int(seconds)}s: {why}")

    # ------------------------------------------------------------------ HTTP
    def _headers(self, pid: str, privacy: str | None) -> dict:
        h = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        key = self.api_key(pid)
        if key:
            h["Authorization"] = f"Bearer {key}"
        p = self.provider(pid)
        priv = privacy if privacy is not None else cfg().get("privacy")
        if p.get("privacy_header") and priv and priv != "any":
            h["X-FreeLLM-Privacy"] = str(priv)
        return h

    def _client(self, connect: float, read: float | None) -> httpx.Client:
        t = httpx.Timeout(connect=connect, read=read, write=15.0, pool=5.0)
        return httpx.Client(timeout=t, transport=self._transport) if self._transport else httpx.Client(timeout=t)

    # ------------------------------------------------------------------ streaming
    def generate_stream(self, messages: list[dict], *, profile: str | None = None, model: str | None = None,
                        tools: list[dict] | None = None, rid: str | None = None, voice: bool = False,
                        privacy: str | None = None, max_tokens: int | None = None,
                        response_format: dict | None = None, label: str = "chat"):
        """Yield events: route, failover, token, done, error. See module docstring."""
        c = cfg()
        rid = rid or uuid.uuid4().hex[:12]
        state = {"cancelled": threading.Event(), "resp": None, "reason": ""}
        with self._lock:
            self._active[rid] = state
        routes = self.routes(profile, model)
        failovers, reasons = 0, []
        t_turn = time.monotonic()
        try:
            if not routes:
                yield {"type": "error", "error": "config", "message": "no route configured for this profile",
                       "after_output": False, "failovers": 0}
                return
            for i, (pid, mdl) in enumerate(routes):
                if state["cancelled"].is_set():
                    yield {"type": "error", "error": "cancelled", "message": "cancelled",
                           "after_output": False, "failovers": failovers}
                    return
                wait = self.cooling(pid)
                if wait and i < len(routes) - 1:
                    reasons.append(f"{pid}: cooling down ({int(wait)}s)")
                    continue
                if tools and not self.get_model_capabilities(pid, mdl)["tools"]:
                    reasons.append(f"{pid}:{mdl}: no verified tool support")
                    continue
                attempts = 1 + (0 if voice else int(c["max_retries"]))
                for attempt in range(attempts):
                    yield {"type": "route", "provider": pid, "model": mdl, "attempt": attempt + 1}
                    outcome = yield from self._one(pid, mdl, messages, tools, state, voice=voice, privacy=privacy,
                                                   max_tokens=max_tokens, response_format=response_format,
                                                   rid=rid, label=label, failovers=failovers)
                    if outcome is None:          # success: _one yielded "done"
                        return
                    err, shown = outcome
                    if shown or err.kind == "cancelled":
                        yield {"type": "error", "error": err.kind, "message": str(err), "after_output": shown,
                               "failovers": failovers}
                        return
                    reasons.append(f"{pid}:{mdl}: {err}")
                    if err.kind == "connect" and err.retryable and attempt + 1 < attempts:
                        time.sleep(0.25 * (2 ** attempt))
                        continue
                    if err.kind == "rate_limit":
                        self._rate[pid] = {"at": time.strftime("%H:%M:%S"), "retry_after_s": err.retry_after}
                        self._cooldown(pid, err.retry_after or c["cooldown_seconds"], "rate limited")
                    elif err.kind in ("timeout", "connect", "server", "auth"):
                        self._cooldown(pid, c["cooldown_seconds"] * (5 if err.kind == "auth" else 1), err.kind)
                    break
                if i < len(routes) - 1:
                    failovers += 1
                    yield {"type": "failover", "from": f"{pid}:{mdl}", "reason": reasons[-1] if reasons else ""}
            yield {"type": "error", "error": "all_failed",
                   "message": "; ".join(reasons) or "every route failed",
                   "after_output": False, "failovers": failovers,
                   "elapsed_ms": int((time.monotonic() - t_turn) * 1000)}
        finally:
            with self._lock:
                self._active.pop(rid, None)

    def _one(self, pid, mdl, messages, tools, state, *, voice, privacy, max_tokens, response_format,
             rid, label, failovers):
        """One HTTP attempt. Yields token / done events. Returns None on success, else (error, shown)."""
        c = cfg()
        first_to = float(c["voice_first_token_timeout"] if voice else c["first_token_timeout"])
        total_to = float(c["request_timeout"])
        try:
            prov = self.provider(pid)
            url = str(prov["base_url"]).rstrip("/") + "/chat/completions"
        except ProviderError as e:
            return e, False
        body: dict = {"model": mdl, "messages": messages, "stream": True,
                      "stream_options": {"include_usage": True}}
        if tools:
            body["tools"] = tools
        if max_tokens:
            body["max_tokens"] = int(max_tokens)
        if response_format:
            body["response_format"] = response_format
        t0 = time.monotonic()
        meta = {"rid": rid, "label": label, "provider": pid, "model": mdl, "tools": bool(tools),
                "voice": voice}
        shown = False
        timer_reason = {"why": ""}
        got_first = threading.Event()

        def watchdog(kind, secs):
            def fire():
                if kind == "first" and got_first.is_set():
                    return
                timer_reason["why"] = kind
                self._close(state)
            t = threading.Timer(secs, fire)
            t.daemon = True
            t.start()
            return t
        timers = [watchdog("first", first_to), watchdog("total", total_to)]
        text_parts: list[str] = []
        calls: dict[int, dict] = {}
        usage, finish, ttft = {}, None, None
        headers = {}
        try:
            with self._client(float(c["connect_timeout"]), max(first_to, 60.0)) as client:
                with client.stream("POST", url, json=body, headers=self._headers(pid, privacy)) as resp:
                    state["resp"] = resp
                    headers = {k.lower(): v for k, v in resp.headers.items() if k.lower().startswith("x-freellm")}
                    if resp.status_code >= 400:
                        raw = resp.read().decode("utf-8", "replace")
                        raise self._http_error(resp.status_code, raw, resp.headers)
                    for line in resp.iter_lines():
                        if state["cancelled"].is_set():
                            raise ProviderError("cancelled", "cancelled")
                        if not line or line.startswith(":") or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            continue
                        if isinstance(chunk.get("error"), dict):
                            e = chunk["error"]
                            raise ProviderError("rate_limit" if "rate" in str(e.get("type", "")) else "stream",
                                                str(e.get("message") or e))
                        if chunk.get("usage"):
                            u = chunk["usage"]
                            usage = {"in": u.get("prompt_tokens") or 0, "out": u.get("completion_tokens") or 0}
                        for ch in chunk.get("choices") or []:
                            finish = ch.get("finish_reason") or finish
                            delta = ch.get("delta") or {}
                            if delta.get("content"):
                                if ttft is None:
                                    ttft = int((time.monotonic() - t0) * 1000)
                                    got_first.set()
                                shown = True
                                text_parts.append(delta["content"])
                                yield {"type": "token", "text": delta["content"]}
                            for tc in delta.get("tool_calls") or []:
                                if ttft is None:
                                    ttft = int((time.monotonic() - t0) * 1000)
                                    got_first.set()
                                shown = True       # a tool call was decided: never replay this request
                                slot = calls.setdefault(int(tc.get("index") or 0), {"id": "", "name": "", "arguments": ""})
                                if tc.get("id"):
                                    slot["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    slot["name"] = fn["name"]
                                if fn.get("arguments"):
                                    a = fn["arguments"]
                                    slot["arguments"] += a if isinstance(a, str) else json.dumps(a)
        except ProviderError as e:
            if timer_reason["why"] and e.kind == "cancelled":
                e = ProviderError("timeout", f"no reply within {int(first_to if timer_reason['why'] == 'first' else total_to)}s")
            return self._fail(meta, e, t0, shown, failovers)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            # Refused = nothing listening: retrying just doubles the wait (~2 s per refusal on Windows).
            return self._fail(meta, ProviderError("connect", f"can't reach {pid} ({type(e).__name__})",
                                                  retryable=isinstance(e, httpx.ConnectTimeout)),
                              t0, shown, failovers)
        except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError, httpx.StreamClosed) as e:
            if state["cancelled"].is_set() and not timer_reason["why"]:
                return self._fail(meta, ProviderError("cancelled", "cancelled"), t0, shown, failovers)
            kind = "timeout" if timer_reason["why"] or isinstance(e, httpx.ReadTimeout) else "stream"
            msg = (f"no reply within {int(first_to)}s" if timer_reason["why"] == "first"
                   else f"reply took longer than {int(total_to)}s" if timer_reason["why"] == "total"
                   else f"stream broke ({type(e).__name__})")
            return self._fail(meta, ProviderError(kind, msg), t0, shown, failovers)
        except httpx.HTTPError as e:
            return self._fail(meta, ProviderError("connect", f"{type(e).__name__}: {e}"), t0, shown, failovers)
        except Exception as e:      # a socket closed under a blocked read (watchdog / cancel) surfaces oddly
            if timer_reason["why"]:
                err = ProviderError("timeout", f"no reply within {int(first_to if timer_reason['why'] == 'first' else total_to)}s")
            elif state["cancelled"].is_set():
                err = ProviderError("cancelled", "cancelled")
            else:
                err = ProviderError("stream", f"{type(e).__name__}: {e}"[:200])
            return self._fail(meta, err, t0, shown, failovers)
        finally:
            for t in timers:
                t.cancel()
            state["resp"] = None
        if state["cancelled"].is_set():
            return self._fail(meta, ProviderError("cancelled", "cancelled"), t0, shown, failovers)
        total = int((time.monotonic() - t0) * 1000)
        tool_calls = [{"id": s["id"] or f"call_{i}", "name": s["name"], "arguments": s["arguments"] or "{}"}
                      for i, s in sorted(calls.items()) if s["name"]]
        done = {"type": "done", "text": "".join(text_parts), "tool_calls": tool_calls, "usage": usage,
                "finish_reason": finish, "provider": pid, "model": mdl, "ttft_ms": ttft, "total_ms": total,
                "failovers": failovers,
                "upstream_provider": headers.get("x-freellm-provider"),
                "upstream_model": headers.get("x-freellm-model"),
                "route_reason": headers.get("x-freellm-route-reason")}
        self.stats.record({**meta, "ok": True, "ttft_ms": ttft, "total_ms": total, "failovers": failovers,
                           "upstream_provider": done["upstream_provider"], "upstream_model": done["upstream_model"],
                           "route_reason": done["route_reason"], "in": usage.get("in"), "out": usage.get("out")})
        self._cool.pop(pid, None)
        yield done
        return None

    def _fail(self, meta, err: ProviderError, t0, shown, failovers):
        self.stats.record({**meta, "ok": False, "error": err.kind, "message": str(err)[:200],
                           "total_ms": int((time.monotonic() - t0) * 1000), "failovers": failovers,
                           "after_output": shown})
        conf.log("ai", f"{meta['provider']}:{meta['model']} failed ({err.kind}): {err}")
        return err, shown

    @staticmethod
    def _http_error(status: int, raw: str, headers) -> ProviderError:
        msg = raw[:300]
        try:
            e = json.loads(raw).get("error") or {}
            msg = str(e.get("message") or msg)
        except Exception:
            pass
        retry = None
        try:
            retry = float(headers.get("retry-after")) if headers.get("retry-after") else None
        except ValueError:
            retry = None
        if status == 429:
            return ProviderError("rate_limit", f"rate limited: {msg}", status=status, retry_after=retry)
        if status in (401, 403):
            return ProviderError("auth", f"HTTP {status}: {msg}", status=status)
        if status >= 500:
            return ProviderError("server", f"HTTP {status}: {msg}", status=status, retry_after=retry)
        return ProviderError("bad_request", f"HTTP {status}: {msg}", status=status)

    # ------------------------------------------------------------------ helpers
    def generate_response(self, messages: list[dict], **kw) -> dict:
        """Non-streaming convenience: run generate_stream to completion and return its done event
        (raises ProviderError when every route failed)."""
        for ev in self.generate_stream(messages, **kw):
            if ev["type"] == "done":
                return ev
            if ev["type"] == "error":
                raise ProviderError(ev["error"], ev["message"])
        raise ProviderError("stream", "no result")

    def execute_tool_call(self, call: dict, registry, **kw) -> str:
        """Tool calls are Helios's, not the model's: hand them to the gated registry."""
        return registry.execute(call["name"], call.get("arguments") or "{}", **kw)

    def _close(self, state: dict) -> None:
        resp = state.get("resp")
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def cancel_request(self, rid: str | None = None) -> int:
        """Cancel one in-flight request (or all with rid=None). Returns how many were cancelled."""
        with self._lock:
            targets = [s for r, s in self._active.items() if rid is None or r == rid]
        for s in targets:
            s["cancelled"].set()
            self._close(s)
        return len(targets)

    def active_requests(self) -> list[str]:
        with self._lock:
            return list(self._active)

    def list_models(self, pid: str, timeout: float = 5.0) -> list[str]:
        p = self.provider(pid)
        with self._client(timeout, timeout) as client:
            r = client.get(str(p["base_url"]).rstrip("/") + "/models", headers=self._headers(pid, "any"))
        if r.status_code >= 400:
            raise self._http_error(r.status_code, r.text, r.headers)
        return [m.get("id") for m in (r.json().get("data") or []) if m.get("id")]

    def health_check(self, pid: str | None = None, timeout: float = 3.0) -> dict:
        """Reachability per provider (GET /models), plus the gateway's own /v1/status when managed."""
        out = {}
        for p in ([pid] if pid else list(cfg()["providers"])):
            t0 = time.monotonic()
            try:
                models = self.list_models(p, timeout)
                h = {"up": True, "models": len(models), "latency_ms": int((time.monotonic() - t0) * 1000)}
            except ProviderError as e:
                h = {"up": False, "error": f"{e.kind}: {e}"}
            except Exception as e:
                h = {"up": False, "error": f"{type(e).__name__}: {e}"[:200]}
            h["checked"] = time.strftime("%H:%M:%S")
            if h["up"] and self.provider(p).get("managed"):
                h["gateway"] = self._gateway_status(p, timeout)
            self._health[p] = h
            out[p] = h
        return out

    def _gateway_status(self, pid: str, timeout: float) -> dict:
        """What FreeLLM itself reports per upstream provider — copied, never invented."""
        root = str(self.provider(pid)["base_url"]).rstrip("/")
        try:
            with self._client(timeout, timeout) as client:
                r = client.get(root + "/status", headers=self._headers(pid, "any"))
            if r.status_code >= 400:
                return {"error": f"HTTP {r.status_code}"}
            s = r.json()
        except Exception as e:
            return {"error": f"{type(e).__name__}"}
        provs = []
        for p in s.get("providers") or []:
            provs.append({k: p.get(k) for k in ("id", "name", "available", "circuitState", "keysAvailable",
                                                "keyCount", "lastError", "retryAfterMs", "usage")
                          if k in p})
        return {"providers": provs, "total": s.get("totalRequests"), "ok": s.get("successRequests"),
                "failed": s.get("failedRequests"), "usage": s.get("usage")}

    def get_provider_status(self, check: bool = False) -> dict:
        if check or not self._health:
            self.health_check()
        c = cfg()
        provs = []
        for pid, p in c["providers"].items():
            provs.append({"id": pid, "label": p.get("label") or pid, "base_url": p.get("base_url"),
                          "managed": bool(p.get("managed")), "has_key": bool(self.api_key(pid)),
                          "cooldown_s": int(self.cooling(pid)), "cooldown_why": self._cool.get(pid, (0, ""))[1],
                          "last_rate_limit": self._rate.get(pid), "health": self._health.get(pid)})
        return {"providers": provs, "profiles": {k: v.get("route") for k, v in c["profiles"].items()},
                "privacy": c.get("privacy"), "stats": self.stats.summary(),
                "active_requests": len(self.active_requests())}


_manager: ProviderManager | None = None
_mlock = threading.Lock()


def manager() -> ProviderManager:
    global _manager
    with _mlock:
        if _manager is None:
            _manager = ProviderManager()
        return _manager
