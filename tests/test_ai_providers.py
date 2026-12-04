"""Helios's own provider engine (2026-12): provider manager, gated tool registry, provider brain,
FreeLLM gateway supervision. Every upstream here is a fake httpx transport scripted with real SSE —
no network, no real gateway, no real MCP servers. These tests are NOT evidence that any real
provider works; see docs/HELIOS_AI_PERFORMANCE_REPORT.md for live results.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from helios import ai_gateway, ai_providers, ai_tools, conf, db, memory, permissions

AI = {
    "providers": {"a": {"kind": "openai", "base_url": "http://a.test/v1", "privacy_header": True},
                  "b": {"kind": "openai", "base_url": "http://b.test/v1"}},
    "profiles": {"fast": {"route": ["a:m1", "b:m2"]}, "smart": {"route": ["a:big"]},
                 "general": {"route": ["a:m1", "b:m2"]}},
    "capabilities": {"a:m1": {"tools": True}, "b:m2": {"tools": True}, "a:big": {"tools": True}},
    "first_token_timeout": 1, "voice_first_token_timeout": 1, "request_timeout": 5, "max_retries": 0,
    "cooldown_seconds": 30, "privacy": "no-training", "default_profile": "auto",
}


# ------------------------------------------------------------------ fake upstreams

def sse(*chunks, done=True) -> bytes:
    out = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)
    return out + (b"data: [DONE]\n\n" if done else b"")


def text(*parts, usage=(12, 4)):
    return ([{"choices": [{"delta": {"content": p}}]} for p in parts]
            + [{"choices": [{"delta": {}, "finish_reason": "stop"}]},
               {"choices": [], "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}])


def call(name, args: dict, cid="c1"):
    a = json.dumps(args)
    return [{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": cid, "function": {"name": name, "arguments": a[:5]}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": a[5:]}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}]


class Stall(httpx.SyncByteStream):
    """A stream that sends `first` and then hangs until closed (watchdog / cancel)."""

    def __init__(self, first=b""):
        self.first, self.closed = first, threading.Event()

    def __iter__(self):
        if self.first:
            yield self.first
        if self.closed.wait(10):
            raise httpx.ReadError("closed")
        yield b"data: [DONE]\n\n"

    def close(self):
        self.closed.set()


class Upstreams:
    """host -> list of scripted replies: a chunk list (SSE 200), an int status, or a callable."""

    def __init__(self, **scripts):
        self.scripts = {h: list(v) for h, v in scripts.items()}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        host = request.url.host.split(".")[0]
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "free"}, {"id": "free-fast"}, {"id": "free-smart"}]})
        if not self.scripts.get(host):
            raise httpx.ConnectError("no route", request=request)
        item = self.scripts[host].pop(0)
        if callable(item):
            return item(request)
        if isinstance(item, int):
            hdr = {"retry-after": "42"} if item == 429 else {}
            return httpx.Response(item, json={"error": {"message": f"upstream said {item}"}}, headers=hdr)
        if isinstance(item, httpx.SyncByteStream):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=item)
        return httpx.Response(200, content=sse(*item),
                              headers={"content-type": "text/event-stream", "x-freellm-provider": "groq",
                                       "x-freellm-model": "groq/openai/gpt-oss-120b", "x-freellm-route-reason": "meta"})

    def bodies(self, host="a"):
        return [json.loads(r.content) for r in self.requests if r.url.host.startswith(host) and r.method == "POST"]


@pytest.fixture
def ai(monkeypatch):
    monkeypatch.setitem(conf.SETTINGS, "ai", json.loads(json.dumps(AI)))

    def make(**scripts):
        up = Upstreams(**scripts)
        mgr = ai_providers.ProviderManager(transport=httpx.MockTransport(up), stats=ai_providers.Stats(path=None),
                                           key_for=lambda pid: f"key-{pid}")
        return mgr, up
    return make


def events(mgr, **kw):
    return list(mgr.generate_stream([{"role": "user", "content": "hi"}], **kw))


# ------------------------------------------------------------------ 1-3 connection, auth, discovery

def test_connection_health_and_model_discovery(ai):
    mgr, up = ai(a=[])
    assert mgr.list_models("a") == ["free", "free-fast", "free-smart"]
    h = mgr.health_check("a")["a"]
    assert h["up"] and h["models"] == 3


def test_every_request_is_authenticated_and_asks_for_no_training(ai):
    mgr, up = ai(a=[text("hello")])
    events(mgr, profile="fast")
    r = [x for x in up.requests if x.method == "POST"][0]
    assert r.headers["authorization"] == "Bearer key-a"
    assert r.headers["x-freellm-privacy"] == "no-training"


def test_rejected_credentials_fail_over_and_sideline_the_provider(ai):
    mgr, up = ai(a=[401], b=[text("from b")])
    evs = events(mgr, profile="fast")
    assert [e["type"] for e in evs if e["type"] in ("failover", "done")] == ["failover", "done"]
    assert evs[-1]["provider"] == "b" and mgr.cooling("a") > 100     # auth errors sit out longer


# ------------------------------------------------------------------ 4-5 conversation + streaming

def test_streaming_tokens_in_order_with_latency_and_upstream(ai):
    mgr, up = ai(a=[text("Good ", "evening, ", "sir.")])
    evs = events(mgr, profile="fast")
    assert [e["text"] for e in evs if e["type"] == "token"] == ["Good ", "evening, ", "sir."]
    done = evs[-1]
    assert done["text"] == "Good evening, sir." and done["usage"] == {"in": 12, "out": 4}
    assert done["ttft_ms"] is not None and done["total_ms"] >= done["ttft_ms"]
    assert done["upstream_provider"] == "groq" and done["upstream_model"] == "groq/openai/gpt-oss-120b"
    s = mgr.stats.summary()[0]
    assert s["route"] == "a:m1" and s["ok"] == 1 and s["ttft_median_ms"] is not None
    assert "hi" not in json.dumps(mgr.stats.rows())                  # metadata only, never content


def test_tool_call_fragments_are_reassembled(ai):
    mgr, up = ai(a=[call("read_file", {"path": "C:/notes.txt"})])
    done = events(mgr, profile="fast", tools=[{"type": "function", "function": {"name": "read_file"}}])[-1]
    assert done["tool_calls"] == [{"id": "c1", "name": "read_file", "arguments": '{"path": "C:/notes.txt"}'}]
    assert up.bodies()[0]["tools"]


# ------------------------------------------------------------------ 8-11 failover, rate limit, timeouts, cancel

def test_failover_before_output_only(ai):
    mgr, up = ai(a=[503], b=[text("ok")])
    evs = events(mgr, profile="fast")
    assert evs[-1]["type"] == "done" and evs[-1]["failovers"] == 1
    assert any(r["ok"] is False and r["error"] == "server" for r in mgr.stats.rows())


def test_error_after_output_is_never_replayed_elsewhere(ai):
    mgr, up = ai(a=[Stall(sse({"choices": [{"delta": {"content": "Half an ans"}}]}, done=False))], b=[text("dup")])
    evs = events(mgr, profile="fast")
    assert evs[-1]["type"] == "error" and evs[-1]["after_output"] is True
    assert not up.bodies("b")                                          # b was never asked


def test_rate_limit_honours_retry_after_and_skips_the_provider(ai):
    mgr, up = ai(a=[429], b=[text("one"), text("two")])
    assert events(mgr, profile="fast")[-1]["provider"] == "b"
    assert 40 < mgr.cooling("a") <= 42
    evs = events(mgr, profile="fast")                                  # a is cooling: straight to b
    assert evs[-1]["provider"] == "b" and len(up.bodies("a")) == 1
    assert mgr.get_provider_status()["providers"][1]["last_rate_limit"]["retry_after_s"] == 42


def test_first_token_timeout_fails_over_fast(ai):
    mgr, up = ai(a=[Stall()], b=[text("quick")])
    t0 = time.monotonic()
    evs = events(mgr, profile="fast")
    assert evs[-1]["type"] == "done" and evs[-1]["provider"] == "b"
    assert time.monotonic() - t0 < 4
    assert any(r.get("error") == "timeout" for r in mgr.stats.rows())


def test_all_routes_failing_reports_every_reason(ai):
    mgr, up = ai(a=[500], b=[429])
    err = events(mgr, profile="fast")[-1]
    assert err["type"] == "error" and err["error"] == "all_failed" and "a:m1" in err["message"] and "b:m2" in err["message"]
    with pytest.raises(ai_providers.ProviderError):
        mgr.generate_response([{"role": "user", "content": "x"}], profile="smart")


def test_cancel_closes_the_stream(ai):
    mgr, up = ai(a=[Stall(sse({"choices": [{"delta": {"content": "thinking"}}]}, done=False))])
    out = []
    th = threading.Thread(target=lambda: out.extend(events(mgr, profile="smart", rid="r1")))
    th.start()
    for _ in range(50):
        if "r1" in mgr.active_requests():
            break
        time.sleep(0.02)
    time.sleep(0.1)
    assert mgr.cancel_request("r1") == 1
    th.join(3)
    assert out[-1]["type"] == "error" and out[-1]["error"] == "cancelled"


def test_refused_connections_are_not_retried_but_timeouts_are(ai, monkeypatch):
    monkeypatch.setitem(conf.SETTINGS["ai"], "max_retries", 1)
    mgr, up = ai()                                                     # nothing listening: refused
    events(mgr, profile="smart")
    assert len([r for r in up.requests if r.method == "POST"]) == 1

    def slow(request):
        raise httpx.ConnectTimeout("timed out", request=request)
    mgr, up = ai(a=[slow, text("second try")])
    assert events(mgr, profile="smart")[-1]["type"] == "done"
    assert len([r for r in up.requests if r.method == "POST"]) == 2


def test_tool_requests_skip_models_without_tool_support(ai, monkeypatch):
    monkeypatch.setitem(conf.SETTINGS["ai"]["capabilities"], "a:m1", {"tools": False})
    mgr, up = ai(a=[], b=[call("read_file", {"path": "x"})])
    done = events(mgr, profile="fast", tools=[{"type": "function", "function": {"name": "read_file"}}])[-1]
    assert done["provider"] == "b" and not up.bodies("a")


# ------------------------------------------------------------------ tool registry + gate

class FakePerms:
    def __init__(self, answer="deny"):
        self.answer, self.asked = answer, []

    def create(self, tool, inp, sink=""):
        self.asked.append((tool, inp, sink))
        return "rid"

    def wait(self, rid, timeout):
        return self.answer

    def deny_all(self):
        pass


class FakeHub:
    def __init__(self):
        self.calls = []

    def tools(self):
        T = lambda n, d, req=(): SimpleNamespace(name=n, description=d, inputSchema={  # noqa: E731
            "type": "object", "title": "x", "properties": {k: {"type": "string", "title": k} for k in req},
            "required": list(req)})
        return {"helios": [T("send_sms", "Text someone the owner added", ("name", "text")),
                           T("weather_report", "Weather now"), T("set_reminder", "Set a reminder", ("text",)),
                           T("gmail_search", "Search e-mail", ("query",))]}

    def call(self, server, tool, args, timeout=150.0):
        self.calls.append((server, tool, args))
        return f"{tool} ok"

    def start(self, timeout=45.0):
        return {}


def registry(perms=None, role=""):
    r = ai_tools.ToolRegistry(perms=perms, role=role, mcp=FakeHub())
    r.begin_turn()
    return r


def test_registry_offers_core_tools_and_finds_more():
    r = registry()
    names = {s["function"]["name"] for s in r.schemas()}
    assert {"read_file", "run_shell", "helios__weather_report", "find_tools"} <= names
    assert "helios__send_sms" not in names
    assert "title" not in json.dumps(r.schemas())                     # cleaned for picky providers
    assert "helios__send_sms" in r.find("text message sms")
    assert "helios__send_sms" in {s["function"]["name"] for s in r.schemas()}


def test_unknown_unoffered_and_malformed_calls_are_refused():
    r = registry()
    assert r.execute("delete_everything", "{}").startswith("Refused")
    assert r.execute("helios__send_sms", '{"name": "Me", "text": "hi"}').startswith("Refused")   # not offered yet
    assert r.execute("helios__set_reminder", "not json").startswith("Error")
    assert r.execute("helios__set_reminder", "{}").startswith("Invalid arguments") and "text" in r.execute("helios__set_reminder", "{}")
    assert not r.mcp.calls


def test_every_call_passes_the_permission_gate():
    perms = FakePerms("deny")
    r = registry(perms)
    r.find("sms")
    assert r.execute("helios__send_sms", {"name": "Me", "text": "hi"}) == "Denied: denied by you"
    assert perms.asked[0][0] == "mcp__helios__send_sms"
    assert r.execute("helios__weather_report", {}) == "weather_report ok"    # read-only: allowed autonomously
    assert r.mcp.calls == [("helios", "weather_report", {})]


def test_background_agent_can_never_send(monkeypatch):
    perms = FakePerms("allow")
    r = registry(perms, role="side")
    r.find("sms")
    assert "background agent" in r.execute("helios__send_sms", {"name": "Me", "text": "hi"})
    assert not perms.asked and not r.mcp.calls


def test_protected_files_and_panic_are_hard_stops(tmp_path, monkeypatch):
    r = registry(FakePerms("allow"))
    out = r.execute("read_file", {"path": "C:/Helios/config/secrets.toml"})
    assert out.startswith("Denied") and "secrets" in out
    assert r.execute("read_file", {"path": str(tmp_path / ".freellm_key")}).startswith("Denied")
    conf.ABORT_FLAG.write_text("stop", encoding="utf-8")
    assert r.execute("helios__weather_report", {}).startswith("Refused: panic")


def test_side_effects_are_not_repeated_in_one_turn():
    perms = FakePerms("allow")
    r = registry(perms)
    r.find("sms")
    assert r.execute("helios__send_sms", {"name": "Me", "text": "hi"}) == "send_sms ok"
    assert r.execute("helios__send_sms", {"name": "Me", "text": "hi"}).startswith("(Already done")
    assert len(r.mcp.calls) == 1
    r.execute("helios__weather_report", {})
    r.execute("helios__weather_report", {})
    assert len(r.mcp.calls) == 3                                        # reads may repeat


def test_tool_results_are_redacted(tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("token gsk_" + "A" * 30, encoding="utf-8")
    assert "[redacted]" in registry().execute("read_file", {"path": str(f)})


# ------------------------------------------------------------------ the brain

@pytest.fixture
def brain(ai, monkeypatch):
    from helios.provider_brain import ProviderBrain
    db.init()
    monkeypatch.setattr(memory, "build_digest", lambda m: "MEMORY-DIGEST: user likes tea")
    monkeypatch.setattr(memory, "log_exchange", lambda *a, **k: None)

    def make(perms=None, **scripts):
        mgr, up = ai(**scripts)
        evs = []
        b = ProviderBrain(emit=lambda k, d: evs.append((k, d)), perms=perms, manager=mgr, mcp=FakeHub())
        return b, evs, up
    return make


def test_basic_conversation_streams_and_records(brain):
    b, evs, up = brain(a=[text("Hello", " sir.")])
    assert b.run_turn("hi") == "Hello sir."
    assert [d for k, d in evs if k == "token"] == ["Hello", " sir."]
    u = next(d for k, d in evs if k == "usage")
    assert u["engine"] == "providers" and u["ttft_ms"] is not None and u["model"] == "a:m1"
    assert u["upstream"] == "groq/openai/gpt-oss-120b"
    msgs = db.conversation_messages(b.session_id)
    assert [m["role"] for m in msgs] == ["user", "assistant"]


def test_tool_round_trip_through_the_gate(brain, tmp_path):
    f = tmp_path / "plan.txt"
    f.write_text("Launch on Friday", encoding="utf-8")
    b, evs, up = brain(a=[call("read_file", {"path": str(f)}), text("It says launch on Friday.")])
    assert b.run_turn("what does my plan say?") == "It says launch on Friday."
    tools = [d for k, d in evs if k == "tool"]
    assert [t["state"] for t in tools] == ["ACTIVE", "DONE"] and "plan.txt" in tools[0]["detail"]
    second = up.bodies()[1]["messages"]
    assert second[-1]["role"] == "tool" and "Launch on Friday" in second[-1]["content"]
    assert second[-2]["tool_calls"][0]["function"]["name"] == "read_file"


def test_context_is_preserved_across_turns(brain):
    b, evs, up = brain(a=[text("Noted."), text("Tea, sir.")])
    b.run_turn("remember I like tea")
    b.run_turn("what do I like?")
    msgs = up.bodies()[1]["messages"]
    assert [m["role"] for m in msgs[1:]] == ["user", "assistant", "user"]
    assert msgs[1]["content"] == "remember I like tea"


def test_private_memory_only_to_no_training_routes(brain, monkeypatch):
    b, evs, up = brain(a=[text("ok"), text("ok")])
    b.run_turn("hi")
    assert "MEMORY-DIGEST" in up.bodies()[0]["messages"][0]["content"]
    monkeypatch.setitem(conf.SETTINGS["ai"], "privacy", "any")
    b.run_turn("hi again")
    assert "MEMORY-DIGEST" not in up.bodies()[1]["messages"][0]["content"]


def test_profiles_by_task_voice_and_manual_choice(brain):
    from helios import provider_brain as pb
    assert pb.choose_profile("hi")["profile"] == "fast"
    assert pb.choose_profile("debug why my build fails and refactor the parser")["profile"] == "smart"
    assert pb.choose_profile("tell me about the history of Hyderabad please")["profile"] == "general"
    assert pb.choose_profile("tell me about the history of Hyderabad please", voice=True)["profile"] == "fast"
    assert pb.choose_profile("/smart hi")["profile"] == "smart"
    pb.set_override(profile="smart")
    assert pb.choose_profile("hi")["reason"] == "pinned profile"
    pb.set_override(model="b:m2")
    assert pb.choose_profile("hi")["model"] == "b:m2"
    pb.set_override()
    assert pb.choose_profile("hi")["reason"] != "pinned profile"
    with pytest.raises(ValueError):
        pb.set_override(model="nope:x")


def test_voice_turn_uses_the_short_chain(brain):
    b, evs, up = brain(a=[text("Yes sir.")])
    b.run_turn("tell me about the history of Hyderabad please", voice=True)
    assert next(d for k, d in evs if k == "model")["tier"] == "fast"


def test_missing_provider_configuration_is_explained(brain, monkeypatch):
    b, evs, up = brain(a=[lambda r: httpx.Response(429, json={"error": {"message": "All providers exhausted for model: free-fast"}})],
                       b=[500])
    b.run_turn("hi")
    err = next(d for k, d in evs if k == "error")
    assert "helios ai setup" in err


def test_router_unavailable_is_explained(brain):
    b, evs, up = brain()                                               # nothing answers at all
    b.run_turn("hi")
    err = next(d for k, d in evs if k == "error")
    assert "gateway" in err.lower()


def test_panic_cancels_the_turn(brain):
    b, evs, up = brain(a=[Stall(sse({"choices": [{"delta": {"content": "long answer"}}]}, done=False))])
    th = threading.Thread(target=b.run_turn, args=("smart question",))
    th.start()
    for _ in range(100):
        if any(k == "token" for k, _ in evs):
            break
        time.sleep(0.02)
    b.panic()
    th.join(3)
    assert not th.is_alive() and not b.ai.active_requests()


# ------------------------------------------------------------------ Antigravity optional

def test_antigravity_is_not_needed_to_start_or_talk(monkeypatch, brain):
    from helios import agy_cli, brain_factory
    from helios.provider_brain import ProviderBrain
    monkeypatch.setattr(conf, "brain_engine", lambda: "providers")
    assert agy_cli.command() == []
    assert isinstance(brain_factory.build_brain(emit=lambda *a: None), ProviderBrain)


def _agy_installed(monkeypatch, answer="agy answered"):
    from helios import agy_brain, agy_cli
    monkeypatch.setattr(agy_cli, "command", lambda: ["agy"])
    calls = []
    monkeypatch.setattr(agy_brain.AntigravityBrain, "_turn", lambda self, *a, **k: (calls.append(a), answer)[1])
    return calls


def test_antigravity_fallback_only_when_enabled(brain, monkeypatch):
    calls = _agy_installed(monkeypatch)
    b, evs, up = brain(a=[500], b=[500])
    b.run_turn("hi")
    assert not calls                                                   # off by default
    monkeypatch.setitem(conf.SETTINGS["ai"], "fallback_to_antigravity", True)
    b2, evs2, _ = brain(a=[500], b=[500])
    assert b2.run_turn("hi") == "agy answered" and len(calls) == 1


def test_slow_failures_are_never_rerun_on_antigravity(brain, monkeypatch):
    calls = _agy_installed(monkeypatch)
    monkeypatch.setitem(conf.SETTINGS["ai"], "fallback_to_antigravity", True)
    monkeypatch.setitem(conf.SETTINGS["ai"], "fallback_fast_window", 0)
    b, evs, up = brain(a=[500], b=[500])
    b.run_turn("hi")
    assert not calls and any(k == "error" for k, _ in evs)


def test_helper_calls_use_the_provider_engine(monkeypatch, ai):
    from helios import llm
    mgr, up = ai(a=[text('{"tier": "light", "reason": "greeting"}')])
    monkeypatch.setattr(ai_providers, "_manager", mgr)
    monkeypatch.setattr(conf, "brain_engine", lambda: "providers")
    res = llm.complete_json("hi", model="haiku", schema={"type": "object"})
    assert res["data"] == {"tier": "light", "reason": "greeting"}
    assert up.bodies()[0]["model"] == "m1" and up.bodies()[0]["response_format"] == {"type": "json_object"}


# ------------------------------------------------------------------ gateway supervision

def test_gateway_key_is_generated_once_and_protected():
    k = ai_gateway.gateway_key()
    assert k.startswith("hfl-") and len(k) > 30 and ai_gateway.gateway_key() == k
    from helios import protected
    assert protected.check(str(ai_gateway.KEY_FILE)) == "Helios/assistant secrets"


def test_one_key_per_provider_no_quota_stacking():
    assert ai_gateway.validate_key("gsk_abc") == ""
    assert "one key per provider" in ai_gateway.validate_key("gsk_a,gsk_b")
    assert ai_gateway.validate_key("") == "empty"


def test_gateway_env_carries_only_helios_keys(monkeypatch):
    monkeypatch.setitem(conf.SETTINGS, "freellm_keys", {"groq_api_key": "gsk_" + "x" * 24})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    env = ai_gateway.build_env()
    assert env["GROQ_API_KEY"].startswith("gsk_") and "OPENAI_API_KEY" not in env
    assert env["FREELLM_API_KEY"] == ai_gateway.gateway_key() and env["CACHE_ENABLED"] == "false"
    assert ai_gateway.configured() == ["groq"]
    monkeypatch.setitem(conf.SETTINGS, "freellm_keys", {"groq_api_key": "k1,k2"})
    with pytest.raises(ValueError):
        ai_gateway.build_env()


def test_private_mode_withholds_keys_of_providers_that_may_train(monkeypatch):
    keys = {"groq_api_key": "gsk_" + "g" * 24, "gemini_api_key": "AIza" + "m" * 30,
            "mistral_api_key": "m" * 32, "nvidia_nim_api_key": "nvapi-" + "n" * 30}
    monkeypatch.setitem(conf.SETTINGS, "freellm_keys", keys)
    monkeypatch.setitem(conf.SETTINGS, "ai", {"privacy": "no-training"})
    env = ai_gateway.build_env()
    assert "GROQ_API_KEY" in env
    assert not {"GEMINI_API_KEY", "MISTRAL_API_KEY", "NVIDIA_NIM_API_KEY"} & set(env)
    monkeypatch.setitem(conf.SETTINGS, "ai", {"privacy": "no-training", "trusted_providers": ["mistral"]})
    assert "MISTRAL_API_KEY" in ai_gateway.build_env()                # the owner checked and opted out
    monkeypatch.setitem(conf.SETTINGS, "ai", {"privacy": "any"})
    assert {"GEMINI_API_KEY", "NVIDIA_NIM_API_KEY"} <= set(ai_gateway.build_env())
    assert set(ai_gateway.PRIVACY) == set(ai_gateway.PROVIDER_KEYS)    # every provider has a verdict


def test_gateway_must_bind_loopback_only():
    assert ai_gateway.only_loopback(["127.0.0.1:3417"])
    assert not ai_gateway.only_loopback(["0.0.0.0:3417"])
    assert not ai_gateway.only_loopback(["127.0.0.1:3417", "192.168.1.5:3417"])
    assert not ai_gateway.only_loopback([])
    assert "127.0.0.1" in (conf.ROOT / "tools" / "freellm_loopback.mjs").read_text(encoding="utf-8")


def test_outbound_policy_unchanged_for_hook_processes(monkeypatch):
    """decide() without the new arguments behaves exactly as before (role from the environment)."""
    pol = ai_tools.policy()
    monkeypatch.setenv("HELIOS_AGENT_ROLE", "side")
    assert pol.decide("mcp__helios__send_sms", {})[0] == "deny"
    monkeypatch.delenv("HELIOS_AGENT_ROLE")
    assert permissions.is_outbound_send("mcp__helios__send_sms")


# ------------------------------------------------------------------ dashboard / admin surface

def test_dashboard_snapshot_shows_no_keys_and_no_invented_quota(monkeypatch):
    from helios import ai_admin, dashboard
    monkeypatch.setitem(conf.SETTINGS, "freellm_keys", {"groq_api_key": "gsk_" + "s" * 24})
    s = ai_admin.snapshot()
    blob = json.dumps(s, default=str)
    assert "gsk_" not in blob and ai_gateway.gateway_key() not in blob
    assert s["gateway"]["providers_configured"] == ["groq"] and "not reported" in s["quota_note"]
    monkeypatch.setattr(conf, "brain_engine", lambda: "providers")
    lim = dashboard.limits()
    assert lim["backend"].startswith("Helios providers") and lim["health"]["ok"] is False
    assert lim["provider"]["session"] is None and lim["ai"]["engine"] == "providers"


def test_dashboard_actions_validate_and_pin():
    from helios import ai_admin, provider_brain
    db.init()
    with pytest.raises(ValueError):
        ai_admin.act({"action": "override", "profile": "turbo"})
    with pytest.raises(ValueError):
        ai_admin.act({"action": "engine", "engine": "skynet"})
    with pytest.raises(ValueError):
        ai_admin.act({"action": "nope"})
    assert ai_admin.act({"action": "override", "profile": "smart"})["override"] == {"profile": "smart"}
    assert provider_brain.choose_profile("hi")["profile"] == "smart"
    assert ai_admin.act({"action": "override", "profile": "auto"})["override"] == {}


def test_a_failed_tool_probe_turns_tools_off_until_it_passes(ai):
    from helios import ai_bench
    mgr, up = ai(a=[text("Paris."), text("no tool, sorry"), text("Paris."), call("get_time", {"city": "Paris"})])
    r = ai_bench.probe(mgr, "a:m1")
    assert r["chat"]["ok"] and not r["tool"]["ok"]
    assert mgr.get_model_capabilities("a", "m1")["tools"] is False
    r = ai_bench.probe(mgr, "a:m1")                                  # re-probe is not blocked by the old failure
    assert r["tool"]["ok"] and mgr.get_model_capabilities("a", "m1")["tools"] is True


def test_benchmark_reports_median_and_p95_from_real_trials(ai, monkeypatch):
    from helios import ai_bench
    mgr, up = ai(a=[text("Paris.") for _ in range(3)])
    monkeypatch.setattr(ai_providers, "_manager", mgr)
    monkeypatch.setattr(conf, "DATA_DIR", conf.LOGS_DIR)               # bench file goes to the test tmp dir
    res = ai_bench.bench(routes=["a:m1"], trials=3, agy=False, tools=False, log=lambda *_: None)
    cold, warm = sorted(res["summary"], key=lambda s: s["phase"])
    assert (cold["phase"], cold["trials"], warm["phase"], warm["trials"]) == ("cold", 1, "warm", 2)
    assert warm["success_rate"] == 1.0 and warm["ttft_median_ms"] is not None and warm["total_p95_ms"] is not None
