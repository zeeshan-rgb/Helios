"""Helios-owned tools for the provider engine.

The model only REQUESTS actions; Helios owns the registry, validates every request and executes it:

  unknown / not-offered tool -> refused       (no tool the model invents ever runs)
  arguments vs the tool's JSON schema -> refused with the reason, so the model can fix them
  hooks/pretooluse.decide()  -> the SAME gate Claude and Antigravity tool calls pass: panic stop,
                                protected credential stores, SSRF, ~/.claude, project manifests,
                                screen-content rules, background-agent outbound ban, YOLO,
                                allow/ask policy and the Approve/Deny prompt (UI / Telegram / voice)
  an identical side-effecting call already done this turn -> not repeated

Tools come from Helios's MCP servers (config/mcp.json: the helios tool server and the computer-use
driver — the same ones Antigravity used), held open over stdio by McpHub, plus a few built-ins
(files, shell, web) from lite_tools. Free-tier models have small context windows, so a turn starts
with a core set and the model can pull in more with find_tools.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import threading

from . import conf

_RESULT_CAP = 6000
_DETAIL_CAP = 800
# Built-ins kept when Helios's MCP server is up (it provides the rest: reminders, apps, memory, ...).
BUILTIN_WITH_MCP = ("read_file", "write_file", "run_shell", "web_fetch", "web_search")
DEFAULT_CORE = [
    "read_file", "write_file", "run_shell", "web_fetch", "web_search",
    "helios__open_app", "helios__set_reminder", "helios__list_reminders", "helios__system_health",
    "helios__weather_report", "helios__remember", "helios__recall_memory", "helios__task_status",
    "helios__prospects_run", "helios__prospects_list", "helios__gmail_search",
    "helios__morning_briefing", "helios__screen_context",
]
# Repeating these in one turn is normal (state changes between looks); everything else is not
# re-executed when an identical call already succeeded this turn.
_REPEATABLE = re.compile(r"^(read_file|web_fetch|web_search|helios__(list_|get_|read|recall|screen_context|"
                         r"perceive|locate|find_ui|task_status|job_status|system_health|browser_(read|snapshot|tabs)|"
                         r"weather|prospects_list|prospect_details|lead_details)|computer__(get|list|screenshot|"
                         r"find|read))")
_NAME_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_policy = None


def policy():
    """hooks/pretooluse.py, loaded the way the agy hook loads it (it is a script, not a package)."""
    global _policy
    if _policy is None:
        spec = importlib.util.spec_from_file_location("helios_pretooluse_inproc",
                                                      conf.ROOT / "hooks" / "pretooluse.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _policy = mod
    return _policy


def _clean_schema(s):
    """Plain JSON schema the free providers accept (no $schema/title/default/additionalProperties)."""
    if isinstance(s, dict):
        return {k: _clean_schema(v) for k, v in s.items()
                if k not in ("$schema", "title", "default", "additionalProperties", "examples")}
    if isinstance(s, list):
        return [_clean_schema(x) for x in s]
    return s


def redact(text: str) -> str:
    return conf.SECRET_RE.sub("[redacted]", str(text))


def detail_for(args: dict) -> str:
    """What a call does, for the chat's activity dropdown (path / command / url / arguments)."""
    if not isinstance(args, dict) or not args:
        return ""
    lines = []
    for k, v in list(args.items())[:6]:
        v = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        lines.append(f"{k}: {v[:300]}")
    return redact("\n".join(lines))[:_DETAIL_CAP]


class McpHub:
    """Persistent stdio sessions to Helios's MCP servers, on a private asyncio loop thread."""

    def __init__(self, servers: dict | None = None):
        self._servers = servers
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict = {}
        self._tools: dict[str, list] = {}
        self._errors: dict[str, str] = {}
        self._stop: asyncio.Event | None = None
        self._lock = threading.Lock()

    def servers(self) -> dict:
        if self._servers is None:
            from . import agy_cli          # config/mcp.json reader (no agy needed)
            self._servers = {n: s for n, s in agy_cli.mcp_servers().items() if s.get("command")}
        return self._servers

    def start(self, timeout: float = 45.0) -> dict:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self.status()
            ready = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(ready,), daemon=True, name="mcp-hub")
            self._thread.start()
        ready.wait(timeout)
        conf.log("ai", f"MCP hub: {', '.join(f'{k}={len(v)} tools' for k, v in self._tools.items()) or 'no servers'}"
                       + (f"; errors: {self._errors}" if self._errors else ""))
        return self.status()

    def _run(self, ready: threading.Event) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._stop = asyncio.Event()
        try:
            self._loop.run_until_complete(self._main(ready))
        except Exception as e:  # pragma: no cover
            conf.log("ai", f"MCP hub stopped: {e}")
        finally:
            ready.set()

    async def _main(self, ready: threading.Event) -> None:
        servers = self.servers()
        pending = {n: asyncio.Event() for n in servers}
        tasks = [asyncio.create_task(self._serve(n, s, pending[n])) for n, s in servers.items()]
        if pending:
            await asyncio.wait([asyncio.create_task(e.wait()) for e in pending.values()], timeout=40)
        ready.set()
        await self._stop.wait()
        for t in tasks:
            t.cancel()

    async def _serve(self, name: str, spec: dict, up: asyncio.Event) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        params = StdioServerParameters(command=spec["command"], args=list(spec.get("args") or []),
                                       env={**os.environ, **(spec.get("env") or {})}, cwd=spec.get("cwd"))
        try:
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    self._sessions[name], self._tools[name] = session, list(listed.tools)
                    up.set()
                    await self._stop.wait()
        except Exception as e:
            self._errors[name] = f"{type(e).__name__}: {e}"[:200]
        finally:
            self._sessions.pop(name, None)
            up.set()

    def tools(self) -> dict[str, list]:
        return dict(self._tools)

    def call(self, server: str, tool: str, args: dict, timeout: float = 150.0) -> str:
        s = self._sessions.get(server)
        if s is None or self._loop is None:
            raise RuntimeError(f"the {server} tool server isn't connected")
        fut = asyncio.run_coroutine_threadsafe(s.call_tool(tool, args), self._loop)
        res = fut.result(timeout)
        parts = []
        for c in getattr(res, "content", None) or []:
            t = getattr(c, "type", "")
            if t == "text":
                parts.append(c.text)
            elif t == "image":
                parts.append("[image returned — not shown to the model]")
            else:
                parts.append(f"[{t} content]")
        out = "\n".join(parts) or "(no output)"
        return ("Error: " + out) if getattr(res, "isError", False) else out

    def status(self) -> dict:
        return {"servers": {n: len(t) for n, t in self._tools.items()}, "errors": dict(self._errors),
                "running": bool(self._thread and self._thread.is_alive())}

    def close(self) -> None:
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)


_hub: McpHub | None = None


def hub() -> McpHub:
    global _hub
    if _hub is None:
        _hub = McpHub()
    return _hub


class ToolRegistry:
    """The tools one brain may offer, with gated execution. One per brain; `role` "side" marks a
    background agent (outbound actions hard-denied by the gate)."""

    def __init__(self, emit=None, perms=None, *, role: str = "", mcp: McpHub | None = None, lite=None):
        from .lite_tools import LiteTools
        self.emit, self.perms, self.role = emit, perms, role
        self.lite = lite if lite is not None else LiteTools(emit=emit, perms=perms)
        self.mcp = mcp
        self.sink = ""
        self.session_id = ""
        self.active: set[str] = set()
        self._done: dict[str, str] = {}
        self._cat: dict[str, dict] | None = None

    # ------------------------------------------------------------------ catalog
    def catalog(self, refresh: bool = False) -> dict[str, dict]:
        if self._cat is not None and not refresh:
            return self._cat
        cat: dict[str, dict] = {}
        mcp_tools = self.mcp.tools() if self.mcp else {}
        for fn in self.lite.schemas():
            f = fn["function"]
            if mcp_tools.get("helios") and f["name"] not in BUILTIN_WITH_MCP:
                continue
            cat[f["name"]] = {"kind": "builtin", "description": f["description"], "schema": f["parameters"]}
        for server, tools in mcp_tools.items():
            for t in tools:
                name = f"{server}__{t.name}"
                if not _NAME_OK.match(name):
                    continue
                cat[name] = {"kind": "mcp", "server": server, "tool": t.name,
                             "description": (t.description or "").strip(),
                             "schema": t.inputSchema or {"type": "object", "properties": {}}}
        self._cat = cat
        return cat

    def core(self) -> list[str]:
        want = conf.SETTINGS.get("ai", {}).get("core_tools") if isinstance(conf.SETTINGS.get("ai"), dict) else None
        names = want if isinstance(want, list) and want else DEFAULT_CORE
        cat = self.catalog()
        return [n for n in names if n in cat]

    def begin_turn(self) -> None:
        self.catalog(refresh=True)
        self.active = set(self.core())
        self._done = {}

    def schemas(self) -> list[dict]:
        cat = self.catalog()
        out = [{"type": "function", "function": {
            "name": n, "description": cat[n]["description"][:1000], "parameters": _clean_schema(cat[n]["schema"])}}
            for n in sorted(self.active) if n in cat]
        if len(cat) > len(self.active):
            out.append({"type": "function", "function": {
                "name": "find_tools",
                "description": ("Find more of Helios's tools (e-mail, browser, screen control, projects, leads, "
                                "Polarion, reports, routines, ...). Returns matching tools and makes them callable "
                                "for the rest of this turn."),
                "parameters": {"type": "object", "properties": {
                    "query": {"type": "string", "description": "What you need to do, e.g. 'click a button'"}},
                    "required": ["query"]}}})
        return out

    def find(self, query: str, limit: int = 8) -> str:
        words = [w for w in re.split(r"[^a-z0-9]+", (query or "").lower()) if len(w) > 2]
        scored = []
        for name, t in self.catalog().items():
            hay = (name + " " + t["description"]).lower()
            s = sum(hay.count(w) for w in words)
            if s:
                scored.append((s, name))
        hits = [n for _, n in sorted(scored, key=lambda x: (-x[0], x[1]))[:limit]]
        if not hits:
            return "No matching tools. Try other words, or do it with run_shell / read_file."
        self.active.update(hits)
        cat = self.catalog()
        return "Now available:\n" + "\n".join(f"- {n}: {cat[n]['description'][:200]}" for n in hits)

    # ------------------------------------------------------------------ execution
    def canonical(self, name: str, args: dict) -> tuple[str, dict]:
        t = self.catalog()[name]
        if t["kind"] == "mcp":
            return f"mcp__{t['server']}__{t['tool']}", dict(args)
        return self.lite._classify_key(name, args)

    def _ask(self, tool: str, inp: dict) -> str:
        if not self.perms:
            return "deny"
        rid = self.perms.create(tool, inp, sink=self.sink)
        return self.perms.wait(rid, 120)

    def execute(self, name: str, arguments, *, call_id: str | None = None) -> str:
        """Validate, gate and run one requested tool call. Always returns a string for the model."""
        if isinstance(arguments, dict):
            args = arguments
        else:
            try:
                args = json.loads(arguments or "{}")
            except ValueError:
                return "Error: the tool arguments were not valid JSON; send a JSON object."
        if not isinstance(args, dict):
            return "Error: the tool arguments must be a JSON object."
        if name == "find_tools":
            return self.find(str(args.get("query", "")))
        cat = self.catalog()
        if name not in cat:
            conf.log("security", f"REFUSED unknown tool from model: {name[:80]}")
            return f"Refused: '{name}' is not one of Helios's tools."
        if name not in self.active:
            return f"Refused: '{name}' isn't enabled for this turn — call find_tools first."
        why = self.validate(cat[name]["schema"], args)
        if why:
            return f"Invalid arguments for {name}: {why}"
        sig = name + json.dumps(args, sort_keys=True, default=str)
        if sig in self._done and not _REPEATABLE.match(name):
            return f"(Already done this turn — not repeated.) Earlier result: {self._done[sig][:1500]}"
        try:
            if conf.ABORT_FLAG.exists():
                return "Refused: panic is engaged — stopped until the user sends a new message."
        except Exception:
            pass
        cname, cinput = self.canonical(name, args)
        decision, reason = policy().decide(cname, cinput, self.session_id, role=self.role, asker=self._ask)
        if decision != "allow":
            return f"Denied: {reason}"
        try:
            t = cat[name]
            if t["kind"] == "mcp":
                if not self.mcp:
                    return "Error: Helios's tool server isn't connected."
                out = self.mcp.call(t["server"], t["tool"], args)
            else:
                out = getattr(self.lite, f"_do_{name}")(args)
        except Exception as e:
            conf.log("ai_tools", f"{name} failed: {e}")
            return f"Error running {name}: {e}"
        out = redact(out)
        out = out if len(out) <= _RESULT_CAP else out[:_RESULT_CAP] + "\n…(truncated)"
        if not out.startswith(("Error", "Denied", "Refused")):
            self._done[sig] = out
        return out

    @staticmethod
    def validate(schema: dict, args: dict) -> str:
        try:
            import jsonschema
        except ImportError:  # pragma: no cover
            missing = [k for k in (schema or {}).get("required", []) if k not in args]
            return f"missing {', '.join(missing)}" if missing else ""
        try:
            jsonschema.validate(args, schema or {"type": "object"})
            return ""
        except jsonschema.SchemaError:      # the tool's own schema is malformed: don't block on it
            return ""
        except jsonschema.ValidationError as e:
            where = "/".join(str(p) for p in e.absolute_path)
            return (f"{where}: " if where else "") + str(e.message)[:300]
