"""The local FreeLLM gateway (github.com/Devansh-365/freellm), started and supervised by Helios.

* Loopback only. FreeLLM hard-codes 0.0.0.0, so Helios preloads tools/freellm_loopback.mjs and then
  checks the socket it actually bound; a gateway listening anywhere else is stopped at once.
* Authenticated. Helios generates the gateway's master key (data/.freellm_key) and sends it on every
  request; nothing else on the machine can spend your provider quotas through it.
* Provider keys live in config/secrets.toml [freellm_keys] (set with hidden prompts by
  `helios ai setup <provider>`), reach the gateway only as environment variables of its own
  process — never a .env file — and are redacted from its log.
* One key per provider. FreeLLM can rotate several keys per provider to multiply free quota;
  Helios refuses that (it circumvents the providers' per-account limits).
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from . import conf

KEY_FILE = conf.DATA_DIR / ".freellm_key"
LOG_NAME = "freellm"
SECRETS_SECTION = "freellm_keys"
LOOPBACK_PRELOAD = conf.ROOT / "tools" / "freellm_loopback.mjs"
# Helios provider id -> (secrets.toml key, FreeLLM environment variable)
PROVIDER_KEYS = {
    "groq": ("groq_api_key", "GROQ_API_KEY"),
    "gemini": ("gemini_api_key", "GEMINI_API_KEY"),
    "mistral": ("mistral_api_key", "MISTRAL_API_KEY"),
    "cerebras": ("cerebras_api_key", "CEREBRAS_API_KEY"),
    "nim": ("nvidia_nim_api_key", "NVIDIA_NIM_API_KEY"),
    "github": ("github_models_api_key", "GITHUB_MODELS_API_KEY"),
    "cloudflare": ("cloudflare_api_key", "CLOUDFLARE_API_KEY"),
}
SIGNUP = {
    "groq": "https://console.groq.com/keys",
    "gemini": "https://aistudio.google.com/apikey",
    "mistral": "https://console.mistral.ai/api-keys",
    "cerebras": "https://cloud.cerebras.ai",
    "nim": "https://build.nvidia.com",
    "github": "https://github.com/settings/tokens (fine-grained token, 'Models: read')",
    "cloudflare": "https://dash.cloudflare.com (Workers AI token + account id)",
}
# Helios's OWN check of each provider's training terms (2026-12-05), stricter than FreeLLM's catalog
# (last verified 2026-04). In the private modes (privacy = no-training / local) a provider's key is
# only handed to the gateway when the verdict is "no-training" — or the owner listed the provider
# in [ai].trusted_providers after checking it themselves (e.g. Mistral after opting out of training).
PRIVACY = {
    "groq": ("no-training", "Groq docs: API inputs/outputs are not used for training; zero data retention "
                            "can be enabled in console Data Controls.", "https://console.groq.com/docs/your-data"),
    "cerebras": ("no-training", "Cerebras: prompt content and API requests/responses are not retained.",
                 "https://cloud.cerebras.ai/privacy"),
    "cloudflare": ("no-training", "Workers AI: customer content is not used to train models.",
                   "https://developers.cloudflare.com/workers-ai/platform/privacy/"),
    "gemini": ("trains", "Gemini API unpaid tier: content may be used to improve Google products and may be "
                         "human-reviewed (paid tier is excluded).", "https://ai.google.dev/gemini-api/terms"),
    "mistral": ("trains-unless-opted-out", "Experiment (free) plan API data may be used for training unless "
                "you switch it off in Admin Console > Privacy.",
                "https://help.mistral.ai/en/articles/455207"),
    "nim": ("unverified", "build.nvidia.com trial use is governed by the API Trial Terms (sections 2-3); Helios "
                          "could not confirm a no-training commitment for trial use.",
            "https://developer.nvidia.com/legal/terms"),
    "github": ("unverified", "No GitHub Models-specific training/retention statement was found (the Copilot "
                             "docs cover other products).", "https://docs.github.com/en/github-models"),
}
PRIVACY_CHECKED = "2026-12-05"


def allowed_providers(privacy: str | None = None) -> list[str]:
    """Providers whose keys may go to the gateway under the current privacy setting."""
    from . import ai_providers
    c = ai_providers.cfg()
    mode = str(privacy or c.get("privacy") or "no-training")
    if mode == "any":
        return sorted(PROVIDER_KEYS)
    trusted = {str(p).lower() for p in (c.get("trusted_providers") or [])}
    return sorted(p for p in PROVIDER_KEYS if PRIVACY.get(p, ("unverified",))[0] == "no-training" or p in trusted)


GDEFAULTS = {"dir": "D:/Helios/tools/freellm/apps/gateway", "port": 3417, "node": "", "autostart": True,
             "log_level": "warn", "route_timeout_ms": 30000, "cloudflare_account_id": "", "ollama_models": ""}


def gcfg() -> dict:
    g = conf.SETTINGS.get("ai", {}).get("gateway", {}) if isinstance(conf.SETTINGS.get("ai"), dict) else {}
    return {**GDEFAULTS, **(g if isinstance(g, dict) else {})}


def gateway_key() -> str:
    """The gateway's master key, created once. Never logged or shown."""
    try:
        k = KEY_FILE.read_text(encoding="utf-8").strip()
        if k:
            return k
    except Exception:
        pass
    k = "hfl-" + secrets.token_urlsafe(32)
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    KEY_FILE.write_text(k, encoding="utf-8")
    return k


def provider_keys() -> dict[str, str]:
    sec = conf.SETTINGS.get(SECRETS_SECTION, {})
    sec = sec if isinstance(sec, dict) else {}
    return {pid: str(sec.get(skey) or "").strip() for pid, (skey, _env) in PROVIDER_KEYS.items()}


def configured() -> list[str]:
    """Provider ids that have a key (values never returned)."""
    out = [p for p, v in provider_keys().items() if v]
    if gcfg().get("ollama_models"):
        out.append("ollama")
    return out


def validate_key(value: str) -> str:
    """'' if acceptable, else why not. Several comma-separated keys = quota stacking -> refused."""
    v = (value or "").strip()
    if not v:
        return "empty"
    if "," in v or any(ch.isspace() for ch in v):
        return ("one key per provider: several keys to multiply a free tier circumvents the "
                "provider's per-account limits, so Helios doesn't do it")
    return ""


def build_env() -> dict:
    """The gateway process's environment: the machine's, minus any provider key that might be
    lying around in it, plus exactly the keys configured in Helios."""
    g = gcfg()
    env = {k: v for k, v in os.environ.items()
           if not (k.endswith("_API_KEY") or k.startswith(("FREELLM_", "GITHUB_MODELS", "CLOUDFLARE_")))}
    allowed = set(allowed_providers())
    for pid, value in provider_keys().items():
        if value and pid not in allowed:
            conf.log("ai", f"{pid} key not given to the gateway: its training terms are "
                           f"'{PRIVACY.get(pid, ('unverified',))[0]}' and privacy is private "
                           "(add it to [ai].trusted_providers once you've checked)")
            continue
        if value:
            why = validate_key(value)
            if why:
                raise ValueError(f"{pid}: {why}")
            env[PROVIDER_KEYS[pid][1]] = value
    sec = conf.SETTINGS.get(SECRETS_SECTION) or {}
    acct = (sec.get("cloudflare_account_id") if isinstance(sec, dict) else "") or g.get("cloudflare_account_id")
    if acct:                                     # kept in secrets.toml by `helios ai setup cloudflare`
        env["CLOUDFLARE_ACCOUNT_ID"] = str(acct)
    if g.get("ollama_models"):
        env["OLLAMA_MODELS"] = str(g["ollama_models"])
        env["OLLAMA_BASE_URL"] = "http://127.0.0.1:11434"
    env.update({"PORT": str(int(g["port"])), "NODE_ENV": "production", "LOG_LEVEL": str(g["log_level"]),
                "FREELLM_API_KEY": gateway_key(), "CACHE_ENABLED": "false",
                "ROUTE_TIMEOUT_MS": str(int(g["route_timeout_ms"])), "STREAM_IDLE_TIMEOUT_MS": "15000"})
    return env


def node_bin() -> str:
    n = str(gcfg().get("node") or "")
    return n if n and Path(n).exists() else (shutil.which("node") or "")


def entry() -> Path:
    return Path(str(gcfg()["dir"])) / "dist" / "index.mjs"


def installed() -> tuple[bool, str]:
    if not node_bin():
        return False, "Node.js not found (install Node 20+ or set [ai.gateway].node)"
    if not entry().exists():
        return False, f"FreeLLM not built at {entry()} (see docs/HELIOS_AI_PROVIDER_ARCHITECTURE.md)"
    if not LOOPBACK_PRELOAD.exists():
        return False, "tools/freellm_loopback.mjs is missing"
    return True, ""


def base_url() -> str:
    return f"http://127.0.0.1:{int(gcfg()['port'])}"


def healthy(timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(base_url() + "/healthz", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def bound_addresses(pid: int) -> list[str]:
    """Listening addresses of a process (and its children)."""
    try:
        import psutil
        procs = [psutil.Process(pid)]
        procs += procs[0].children(recursive=True)
        out = []
        for p in procs:
            for c in p.net_connections(kind="tcp"):
                if c.status == psutil.CONN_LISTEN:
                    out.append(f"{c.laddr.ip}:{c.laddr.port}")
        return out
    except Exception as e:
        conf.log("ai", f"bound-address check failed: {e}")
        return []


def only_loopback(addrs: list[str]) -> bool:
    return bool(addrs) and all(a.rsplit(":", 1)[0] in ("127.0.0.1", "::1") for a in addrs)


class Gateway:
    """One supervised FreeLLM process."""

    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.error = ""
        self.started_at: float | None = None
        self._lock = threading.Lock()

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, wait: float = 15.0) -> bool:
        with self._lock:
            if self.running() and healthy():
                return True
            ok, why = installed()
            if not ok:
                self.error = why
                return False
            if healthy():
                # Something already answers on our port: only adopt it if it accepts OUR key.
                if self._accepts_our_key():
                    self.error = ""
                    return True
                self.error = f"port {gcfg()['port']} is taken by something that isn't Helios's gateway"
                return False
            try:
                env = build_env()
            except ValueError as e:
                self.error = str(e)
                return False
            cmd = [node_bin(), "--import", LOOPBACK_PRELOAD.resolve().as_uri(), str(entry())]
            self.proc = subprocess.Popen(cmd, cwd=str(entry().parent.parent), env=env,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, creationflags=0x08000000)
            threading.Thread(target=self._pump, args=(self.proc,), daemon=True, name="freellm-log").start()
            t_end = time.monotonic() + wait
            while time.monotonic() < t_end and self.proc.poll() is None and not healthy(0.5):
                time.sleep(0.2)
            if not healthy():
                self.error = "the gateway didn't come up (see logs/freellm.log)"
                self._kill()
                return False
            addrs = bound_addresses(self.proc.pid)
            if not only_loopback(addrs):
                self.error = f"refused: gateway bound to {addrs or 'an unknown address'} instead of loopback"
                conf.log("security", f"FreeLLM gateway stopped: {self.error}")
                self._kill()
                return False
            self.error, self.started_at = "", time.time()
            conf.log("ai", f"FreeLLM gateway up on {', '.join(addrs)} with providers: {', '.join(configured()) or 'none'}")
            return True

    def _accepts_our_key(self) -> bool:
        try:
            req = urllib.request.Request(base_url() + "/v1/models",
                                         headers={"Authorization": f"Bearer {gateway_key()}"})
            with urllib.request.urlopen(req, timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    @staticmethod
    def _pump(proc: subprocess.Popen) -> None:
        for raw in iter(proc.stdout.readline, b""):
            conf.log(LOG_NAME, raw.decode("utf-8", "replace").rstrip())   # conf.log redacts key shapes

    def _kill(self) -> None:
        if self.proc is not None:
            from .proc_util import kill_tree
            try:
                kill_tree(self.proc)
            except Exception:
                pass
        self.proc = None

    def stop(self) -> None:
        with self._lock:
            self._kill()
            self.started_at = None

    def restart(self) -> bool:
        self.stop()
        return self.start()

    def status(self) -> dict:
        ok, why = installed()
        addrs = bound_addresses(self.proc.pid) if self.running() else []
        return {"installed": ok, "install_issue": why, "running": self.running(), "healthy": healthy(1.0),
                "addresses": addrs, "loopback_only": only_loopback(addrs) if addrs else None,
                "providers_configured": configured(), "error": self.error, "port": int(gcfg()["port"]),
                "uptime_s": int(time.time() - self.started_at) if self.started_at else None}


_gw: Gateway | None = None


def gateway() -> Gateway:
    global _gw
    if _gw is None:
        _gw = Gateway()
    return _gw
