#!/usr/bin/env python3
"""Helios command line - `helios <command>`.

Installed on PATH by install.ps1 as a thin shim (bin/helios.cmd) that runs this file with the
install's own venv Python, so all deps are importable. Keep this dependency-light at import time.

Commands:
  onboard   run the setup wizard (connect a brain, voice, onboarding, apps)
  start     launch Helios in the background (if not already running)
  stop      ask a running Helios to quit
  restart   stop, then start
  update    update to the latest code (keeps venv/data/settings), then restart
  status    is Helios running?
  where     print the install folder
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Windows consoles default to cp1252, which can't encode the status glyphs (* o) we print - make
# stdout/stderr UTF-8 so `helios status`/`start` don't crash with UnicodeEncodeError.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

REPO = Path(__file__).resolve().parent
_SCRIPTS = "Scripts" if os.name == "nt" else "bin"
VENV_PYW = REPO / ".venv" / _SCRIPTS / ("pythonw.exe" if os.name == "nt" else "python")
VENV_PY = REPO / ".venv" / _SCRIPTS / ("python.exe" if os.name == "nt" else "python")  # for pip
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW (no console flash)


def _conf():
    sys.path.insert(0, str(REPO))
    from helios import conf
    return conf


def _is_running() -> bool:
    import urllib.request
    try:
        urllib.request.urlopen(_conf().BASE_URL + "/health", timeout=3)
        return True
    except Exception:
        return False


def cmd_onboard(_args) -> int:
    """Run the interactive setup wizard in this console."""
    sys.path.insert(0, str(REPO))
    import setup
    return setup.run_wizard()


def cmd_status(_args) -> int:
    if _is_running():
        print(f"* Helios is running at {_conf().BASE_URL}")
        return 0
    print("o Helios is not running.")
    return 1


def cmd_start(_args) -> int:
    if _is_running():
        print("Helios is already running.")
        return 0
    if not VENV_PYW.exists():
        print("! Helios isn't fully installed. Re-run the installer, then `helios onboard`.")
        return 1
    subprocess.Popen([str(VENV_PYW), str(REPO / "run_helios.pyw")],
                     cwd=str(REPO), creationflags=_NO_WINDOW, close_fds=True)
    print("Starting Helios...  (summon with Ctrl+Alt+J)")
    return 0


def cmd_stop(_args) -> int:
    if not _is_running():
        print("Helios is not running.")
        return 0
    import urllib.request
    conf = _conf()
    req = urllib.request.Request(conf.BASE_URL + "/quit", method="POST",
                                 headers={"X-Auth-Token": conf.auth_token() or ""})
    try:
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass
    time.sleep(1.5)
    if not _is_running():
        print("Helios stopped.")
        return 0
    print("Couldn't confirm shutdown - it may still be closing.")
    return 1


def cmd_restart(_args) -> int:
    cmd_stop(None)
    time.sleep(1.0)
    return cmd_start(None)


def cmd_where(_args) -> int:
    print(REPO)
    return 0


def cmd_memory(args) -> int:
    """Inspect what Helios remembers: `helios memory [list [category] | search <words> |
    forget <id>]`. The items are plain Markdown notes in the vault ([paths].vault)."""
    conf = _conf()
    from helios import memory_store
    args = list(args or [])
    action = args.pop(0).lower() if args else "list"
    if action == "list":
        cat = args[0].lower() if args else None
        if cat and cat not in memory_store.CATEGORIES:
            print(f"Unknown category. Use one of: {', '.join(memory_store.CATEGORIES)}")
            return 2
        print(memory_store.format_items(memory_store.items(cat)))
    elif action == "search" and args:
        print(memory_store.format_items(memory_store.recall(" ".join(args), limit=20)))
    elif action == "forget" and args:
        res = memory_store.forget(" ".join(args))
        if res["deleted"]:
            print(f"Forgotten: {res['deleted'][0]['text']}")
        elif res["candidates"]:
            print("Several items match — forget one by id:\n"
                  + memory_store.format_items(res["candidates"]))
        else:
            print("Nothing matching that is remembered.")
    else:
        print("usage: helios memory [list [category] | search <words> | forget <id or words>]")
        return 2
    print(f"\n(vault: {conf.vault_path()})")
    return 0


def cmd_learn(args) -> int:
    """Learning loop: `helios learn [YYYY-MM-DD] [--force] [--no-llm] | review | approve <id> |
    reject <id>`. Learning only adds memory items; new rules/skills wait for `approve`."""
    _conf()
    from helios import learning, memory_store
    args = list(args or [])
    action = args[0].lower() if args else ""
    if action == "review":
        found = learning.review()
        print(memory_store.format_items(found) if found else "No lessons are waiting for approval.")
    elif action in ("approve", "reject") and len(args) > 1:
        it = (learning.approve if action == "approve" else learning.reject)(args[1])
        print(f"{action.title()}d: {it['text']}" if it else "No pending lesson with that id.")
        if not it:
            return 1
    elif action in ("", "--force", "--no-llm") or re.fullmatch(r"\d{4}-\d{2}-\d{2}", action):
        day = action if re.fullmatch(r"\d{4}-\d{2}-\d{2}", action) else None
        res = learning.learn_from_daily(day, use_llm="--no-llm" not in args,
                                        force="--force" in args)
        print(learning.format_report(res))
        if any(r["status"] == "pending" for r in res.get("lessons", [])):
            print("\nReview with `helios learn review`, then `helios learn approve <id>`.")
    else:
        print("usage: helios learn [YYYY-MM-DD] [--force] [--no-llm] | review | "
              "approve <id> | reject <id>")
        return 2
    return 0


def cmd_voice_check(args) -> int:
    """Check every piece of the voice pipeline; --mic also records 3 s to check your mic levels
    (say something during it — nothing is saved); --speak also plays a test line."""
    _conf()
    from helios.voice import diagnostics
    mic = bool(args and "--mic" in args)
    print("Helios voice check (loads the models — takes a few seconds)...\n")
    if mic:
        print("Mic test: say a sentence in your normal voice for the next 3 seconds...\n")
    worst = "ok"
    for name, status, detail in diagnostics.run_checks(mic=mic):
        mark = {"ok": "[ok]  ", "warn": "[warn]", "fail": "[FAIL]"}[status]
        print(f"  {mark} {name:15s} {detail}")
        if status == "fail" or (status == "warn" and worst == "ok"):
            worst = status
    if args and "--speak" in args:
        print("\nSpeaking a test line through your speakers...")
        diagnostics.speak_test()
    print({"ok": "\nVoice is ready.", "warn": "\nVoice works, with warnings above.",
           "fail": "\nVoice has problems — see [FAIL] lines above."}[worst])
    return 1 if worst == "fail" else 0


def cmd_gemini_login(_args) -> int:
    """Sign Helios's private Gemini CLI home into a Google account (engine = "gemini")."""
    _conf()
    from helios import gemini_cli
    cmd = gemini_cli.command()
    if not cmd:
        print("! The Gemini CLI isn't installed. Run: npm install -g @google/gemini-cli")
        return 1
    gemini_cli.ensure_settings()
    gemini_cli.WORKSPACE.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["GEMINI_CLI_HOME"] = str(gemini_cli.HOME)
    env.pop("GEMINI_CLI_SYSTEM_SETTINGS_PATH", None)
    print("Opening the Gemini CLI for Helios (its own sign-in, separate from your personal one).")
    print("Choose 'Sign in with Google', finish in your browser, then type /quit to come back.\n")
    rc = subprocess.call(cmd, env=env, cwd=str(gemini_cli.WORKSPACE))
    print("\nSigned in." if gemini_cli.signed_in() else
          "\n! No Google sign-in found yet — run `helios gemini-login` again.")
    return rc


# ---- uninstall ---------------------------------------------------------------
def _run_ps(script: str) -> None:
    """Run a short PowerShell snippet, swallowing errors (best-effort system tweaks)."""
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       creationflags=_NO_WINDOW, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _remove_from_user_path(bin_dir: Path) -> None:
    """Drop `bin_dir` from the USER Path env var (reverses install.ps1's PATH append)."""
    t = str(bin_dir).rstrip("\\").replace("'", "''")
    _run_ps(
        "$t = '" + t + "';"
        "$cur = [Environment]::GetEnvironmentVariable('Path','User');"
        "if ($cur) {"
        " $new = (($cur -split ';') | Where-Object { $_ -and ($_.TrimEnd('\\') -ine $t) }) -join ';';"
        " [Environment]::SetEnvironmentVariable('Path', $new, 'User');"
        "}"
    )


def _kill_under_dir(root: Path) -> None:
    """Force-kill the app's background **pythonw** processes under `root` (orb / voice daemon /
    main app) so they release locks on the folder we're about to delete. The uninstaller itself
    runs as python.exe (and its command line is the CLI), so a pythonw-only kill that also skips
    anything matching `helios_cli` can never terminate us."""
    r = str(root).replace("'", "''")
    _run_ps(
        "$root = '" + r + "';"
        "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" |"
        " Where-Object { $_.CommandLine -and ($_.CommandLine -like ('*' + $root + '*'))"
        " -and ($_.CommandLine -notlike '*helios_cli*') } |"
        " ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )


def _purge_user_data(conf) -> None:
    """Delete the Obsidian vault + faster-whisper model cache (opt-in only). Best effort; never
    touches the rest of the HF cache or the pip cache."""
    try:
        vault = conf.vault_path()
        if vault and Path(vault).exists():
            shutil.rmtree(vault, ignore_errors=True)
            print(f"  removed Obsidian vault: {vault}")
    except Exception as e:
        print(f"  (could not remove vault: {e})")
    hf_home = os.environ.get("HF_HOME")
    hub = Path(os.environ.get("HUGGINGFACE_HUB_CACHE")
               or (Path(hf_home) / "hub" if hf_home
                   else Path.home() / ".cache" / "huggingface" / "hub"))
    try:
        if hub.exists():
            for d in hub.glob("models--*faster-whisper*"):
                shutil.rmtree(d, ignore_errors=True)
                print(f"  removed model cache: {d.name}")
    except Exception as e:
        print(f"  (could not clean model cache: {e})")


def _spawn_self_delete(root: Path) -> None:
    """Detached .cmd that waits for THIS process (+ the helios.cmd shim) to exit, then removes the
    install dir. Needed because we're running from inside the dir we want to delete."""
    target = str(root)
    script = (
        "@echo off\r\n"
        "set /a n=0\r\n"
        ":retry\r\n"
        "ping 127.0.0.1 -n 3 >nul\r\n"          # ~2s delay (timeout is unreliable when detached)
        'rmdir /s /q "' + target + '" 2>nul\r\n'
        'if not exist "' + target + '" goto done\r\n'
        "set /a n+=1\r\n"
        "if %n% lss 10 goto retry\r\n"
        ":done\r\n"
        'del "%~f0" 2>nul\r\n'
    )
    fd, path = tempfile.mkstemp(suffix=".cmd", prefix="helios-uninstall-")
    with os.fdopen(fd, "w") as f:
        f.write(script)
    subprocess.Popen(["cmd", "/c", path], creationflags=0x00000008, close_fds=True)  # DETACHED_PROCESS


def cmd_uninstall(args) -> int:
    args = args or []
    # Safety: never delete a dev checkout - uninstall is only for installs created by install.ps1.
    if (REPO / ".git").is_dir():
        print("Refusing to uninstall: this looks like a development checkout (.git present), not an")
        print(f"installed copy. `helios uninstall` is for installs from install.ps1.\n    {REPO}")
        return 1
    skip_confirm = "--yes" in args or "-y" in args
    purge = "--purge" in args
    keep_data = "--keep-data" in args
    conf = _conf()

    print(f"This removes Helios from:\n    {REPO}")
    print("  - deletes the install folder, the 'Helios' scheduled task, and the 'helios' PATH entry")
    print("  - Python stays installed")
    if not skip_confirm:
        if input("Proceed with uninstall? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Cancelled. Nothing was changed.")
            return 1

    if purge:
        do_purge = True
    elif keep_data:
        do_purge = False
    else:
        try:
            vault = conf.vault_path()
        except Exception:
            vault = "(your Obsidian vault)"
        print("\nAlso delete your Obsidian vault (Helios's memory) and downloaded model caches?")
        print(f"  vault: {vault}")
        print("  Recommended only if you're NOT reinstalling Helios.")
        do_purge = input("Delete that data too? [y/N] ").strip().lower() in ("y", "yes")

    print("\nUninstalling...")
    try:
        cmd_stop(None)
    except Exception:
        pass
    _kill_under_dir(REPO)
    try:
        subprocess.run(["schtasks", "/delete", "/tn", "Helios", "/f"],
                       creationflags=_NO_WINDOW, timeout=20,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    print("  removed scheduled task (if present)")
    _remove_from_user_path(REPO / "bin")
    print("  removed the 'helios' PATH entry")
    if do_purge:
        _purge_user_data(conf)
    else:
        print("  kept your Obsidian vault + model caches")
    _spawn_self_delete(REPO)
    print(f"\nDone - {REPO} will be removed in a few seconds.")
    print("Open a NEW terminal afterward (the 'helios' command is gone). Python was left installed.")
    return 0


# ---- update -----------------------------------------------------------------
def _update_git() -> int:
    """Update a source (git) checkout: fast-forward pull, preserving the user's settings.toml
    (it's tracked but locally edited via the settings UI). Refuses SAFELY if the working tree has
    other uncommitted changes or has diverged from the remote - the user commits/stashes and retries."""
    git = shutil.which("git")
    if not git:
        print("! git not found on PATH - can't update a source checkout. Install Git, or reinstall.")
        return 1
    settings = REPO / "config" / "settings.toml"
    backup = None
    if settings.exists():
        fd, backup = tempfile.mkstemp(suffix=".toml", prefix="helios-settings-")
        os.close(fd)
        shutil.copyfile(settings, backup)
        # Revert local settings edits so the fast-forward pull isn't blocked by them.
        subprocess.run([git, "-C", str(REPO), "checkout", "--", "config/settings.toml"])
    print("Fetching latest...")
    rc = subprocess.run([git, "-C", str(REPO), "pull", "--ff-only"]).returncode
    if rc != 0:
        if backup:
            shutil.copyfile(backup, settings)   # restore the user's settings verbatim
            os.remove(backup)
        print("\n! Update stopped: `git pull --ff-only` failed (uncommitted changes or a diverged")
        print("  branch). Commit or stash your changes, then run `helios update` again.")
        return rc
    if backup:
        # Merge the user's saved values back onto the (possibly updated) committed default.
        merged = subprocess.run([str(VENV_PY), str(REPO / "tools" / "merge_settings.py"),
                                 "--base", str(settings), "--user", backup,
                                 "--out", str(settings)]).returncode
        if merged != 0:
            shutil.copyfile(backup, settings)   # merge failed -> keep the user's settings verbatim
        os.remove(backup)
    if VENV_PY.exists():
        print("Updating dependencies...")
        subprocess.run([str(VENV_PY), "-m", "pip", "install", "-r", str(REPO / "requirements.txt")])
    return 0


def _update_installer() -> int:
    """Update a zip install by re-running the installer (it downloads the latest code, preserves
    .venv + data, and merges settings). Needs the repo reachable (public, or via a configured token)."""
    branch = os.environ.get("HELIOS_BRANCH", "cua-driver")
    repo_dir = str(REPO).replace("'", "''")
    ps = ("$env:HELIOS_DIR='" + repo_dir + "'; $env:HELIOS_BRANCH='" + branch + "';"
          "irm https://raw.githubusercontent.com/NotTimPunt/jarvis/" + branch + "/install.ps1 | iex")
    print(f"Re-running the installer (branch '{branch}')...")
    return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                           "-Command", ps]).returncode


def cmd_update(_args) -> int:
    """Update Helios to the latest code, KEEPING your .venv, data, and settings, then restart.

    Auto-detects the install type: a git checkout is updated with `git pull` (works on a private
    repo via your git auth); a zip install re-runs install.ps1. Helios is stopped first so no
    files/DLLs are locked during the update."""
    was_running = _is_running()
    print("Stopping Helios...")
    try:
        cmd_stop(None)
    except Exception:
        pass
    _kill_under_dir(REPO)          # kill any stray background pythonw holding a lock
    time.sleep(1.0)

    is_git = (REPO / ".git").is_dir()
    rc = _update_git() if is_git else _update_installer()
    if rc != 0:
        print("Update failed - Helios was NOT restarted.")
        return rc

    print("Update complete.")
    if was_running:
        return cmd_start(None)
    print("Run `helios start` to launch the updated Helios.")
    return 0


def cmd_projects(args) -> int:
    """Project manifests: `helios projects [list [--all] | add <folder> [--name N] [--force] |
    changes [name] [--hours N] | check [name] [--only CHECK] | health [name] [--run] |
    show <name> | discover [--days N] | pick <n...>]`."""
    conf = _conf()
    from helios import projects
    args = list(args or [])
    action = args.pop(0).lower() if args else "list"

    def opt(flag, default=None):
        if flag in args:
            i = args.index(flag)
            val = args[i + 1] if i + 1 < len(args) else default
            del args[i:i + 2]
            return val
        return default

    try:
        if action == "list":
            print(projects.format_list(include_inactive="--all" in args))
        elif action == "add" and args:
            name, force = opt("--name"), "--force" in args
            args = [a for a in args if a != "--force"]
            f = projects.add(" ".join(args), name, overwrite=force)
            print(f"Wrote {f}\n\n{f.read_text(encoding='utf-8')}\nReview and edit it; "
                  "`helios projects check <name>` runs its health checks.")
        elif action == "discover":
            days = int(opt("--days", 60))
            print(f"Looking for folders you've worked in over the last {days} days "
                  "(read-only; this can take a minute)...\n")
            found = projects.discover_recent(days)
            (conf.DATA_DIR / "projects_discovered.json").write_text(
                json.dumps(found, indent=1), encoding="utf-8")
            print(projects.format_discovered(found))
            print("\nAdd the ones you want:  helios projects pick 1 3 5")
        elif action == "pick" and args:
            saved = conf.DATA_DIR / "projects_discovered.json"
            if not saved.exists():
                print("Run `helios projects discover` first.")
                return 1
            found = json.loads(saved.read_text(encoding="utf-8"))
            for num in args:
                if not num.isdigit() or not 1 <= int(num) <= len(found):
                    print(f"  {num}: not in the list")
                    continue
                e = found[int(num) - 1]
                try:
                    f = projects.add(e["path"])
                    print(f"  {num}: added {e['path']} -> {f.name}")
                except (ValueError, FileExistsError) as err:
                    print(f"  {num}: skipped {e['path']} ({err})")
        elif action == "changes":
            hours = float(opt("--hours", 24))
            print(projects.format_changes(projects.all_changes(hours, " ".join(args) or None)))
        elif action == "check":
            only = opt("--only")
            print(projects.format_checks(projects.run_checks(" ".join(args) or None, only)))
        elif action == "health":
            from helios import health
            run = "--run" in args
            name = " ".join(a for a in args if a != "--run") or None
            if run:
                print("Running checks, dependency checks and probes (this can take a few minutes)...")
            print("PROJECT HEALTH\n")
            print(health.format_report(health.run_all(name) if run else health.reports(name)))
        elif action == "show" and args:
            p = projects.get(" ".join(args))
            if not p:
                print("No such project.")
                return 1
            print(json.dumps({k: v for k, v in p.items()} | {"state": projects.state(p)},
                             indent=1, default=str)[:6000])
        else:
            print(cmd_projects.__doc__.split(":", 1)[1].strip())
            return 2
    except (KeyError, ValueError, FileExistsError, projects.Busy) as e:
        print(f"Error: {e}")
        return 1
    print(f"\n(manifests: {conf.projects_dir()})")
    return 0


def cmd_night(args) -> int:
    """Night Mode: `helios night [status | run [--only task1,task2] | report [night] | stop |
    on | off]`. `run` runs every scheduled task right now (a manual run)."""
    conf = _conf()
    from helios import night_mode
    args = list(args or [])
    action = args.pop(0).lower() if args else "status"
    if action == "status":
        print(night_mode.status_text())
    elif action == "run":
        only = None
        if "--only" in args:
            i = args.index("--only")
            only = [t.strip() for t in (args[i + 1] if i + 1 < len(args) else "").split(",") if t.strip()]
        print("Running Night Mode now (this can take several minutes)...")
        rec = night_mode.run_night(only=only)
        if rec.get("status") in ("busy", "duplicate"):
            print(f"Not started: {rec['reason']}.")
            return 1
        print(night_mode.latest_report(rec["night"]))
        print(f"(report: {rec.get('report')})")
    elif action == "report":
        print(night_mode.latest_report(args[0] if args else None))
    elif action == "stop":
        from helios.night_mode import scheduler as night
        night.request_stop()
        print("Stop requested — a running Night Mode run stops before its next task.")
    elif action in ("on", "off"):
        conf.update_settings({"night_mode.enabled": action == "on"})
        print(f"Night Mode is now {action.upper()} (restart Helios if it's running).")
    else:
        print(cmd_night.__doc__.split(":", 1)[1].strip())
        return 2
    return 0


def cmd_mcp(args) -> int:
    """Helios's public MCP server: `helios mcp [config | tools | log | antigravity]`. `config`
    prints the JSON for an MCP client; `antigravity` prints the `agy mcp add` command."""
    conf = _conf()
    args = list(args or [])
    action = args[0].lower() if args else "config"
    py = VENV_PYW                   # windowless, like the internal server (no console flash)
    server = REPO / "mcp" / "helios_public_server.py"
    if action == "config":
        entry = {"mcpServers": {"helios": {"command": py.as_posix(), "args": [server.as_posix()]}}}
        print(json.dumps(entry, indent=2))
        print("\nPaste this into your MCP client's config (Antigravity: its mcp_config.json).\n"
              "Only the curated public tools are exposed; every call goes through Helios's "
              "permission gate. See docs/HELIOS_MCP.md.")
    elif action == "tools":
        import importlib.util
        spec = importlib.util.spec_from_file_location("helios_public_server", server)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        c = conf._section("mcp_public")
        print(f"Public MCP server: {'ON' if c.get('enabled', True) else 'OFF'}"
              f"{' (read-only)' if c.get('read_only') else ''}")
        for name, (internal, kind) in mod.TOOLS.items():
            off = " — DISABLED" if name in (c.get("disabled_tools") or []) or \
                (c.get("read_only") and kind != "read") else ""
            print(f"  {name:20} {kind:6} (policy: {internal}){off}")
    elif action == "antigravity":
        # The supported direction only: Antigravity -> MCP -> Helios public server. Registered with
        # Antigravity's own `agy mcp add` (its global MCP config, shared by the IDE and the CLI).
        # Named helios-public, never "helios": that name is the internal server inside Helios's
        # own brain sessions and must not be shadowed.
        agy = str(conf.SETTINGS.get("antigravity", {}).get("bin") or "agy")
        print("Register Helios's public MCP server with Antigravity (IDE + agy CLI):\n")
        print(f'  "{agy}" mcp add helios-public "{py.as_posix()}" "{server.as_posix()}"\n')
        print("Check:   agy mcp list        Remove:  agy mcp remove helios-public")
        print("Or, for one workspace only, put the `helios mcp config` JSON (renamed to "
              "helios-public) in <workspace>\\.agents\\mcp_config.json.")
        print("Full guide: docs/ANTIGRAVITY_MCP.md")
    elif action == "log":
        f = conf.LOGS_DIR / "mcp_public.log"
        print("\n".join(f.read_text(encoding="utf-8").splitlines()[-30:]) if f.exists()
              else "No public MCP calls yet.")
    else:
        print(cmd_mcp.__doc__.split(":", 1)[1].strip())
        return 2
    return 0


def cmd_leads(args) -> int:
    """Lead finder: `helios leads [list [status] | show <id> | contacted <id> | won <id> |
    lost <id> | dismiss <id> | run [service ...] | rates]`. status: new (default), contacted,
    won, lost, dismissed, all. Helios never contacts leads — it drafts the pitch, you send it."""
    _conf()
    from helios import leads
    args = list(args or [])
    action = args.pop(0).lower() if args else "list"
    if action == "list":
        st = args[0].lower() if args else "new"
        print(leads.format_leads(leads.all_leads(None if st == "all" else st)))
    elif action == "show" and args:
        d = leads.get(args[0])
        print(leads.format_leads([d], verbose=True) if d else "No lead with that id.")
    elif action in ("contacted", "won", "lost", "dismiss") and args:
        d = leads.set_status(args[0], "dismissed" if action == "dismiss" else action)
        print(f"{d['title']} -> {d['status']}" if d else "No lead with that id.")
    elif action == "run":
        names = [a for a in args if a in leads.SERVICES] or None
        print("Searching (a few minutes per service)...")
        for r in leads.run(names):
            print(f"{r['service']}: " + (f"FAILED — {r['error']}" if r["error"] else
                  f"{len(r['new'])} new, {len(r['duplicates'])} known, {len(r['dropped'])} dropped ({r['seconds']}s)"))
            for d in r["new"]:
                print("  + " + leads.format_leads([d]))
    elif action == "rates":
        for s in leads.services():
            r = leads.rates(s)
            print(f"{s:18} " + "  ".join(f"{t}: {leads.currency()} {lo:,}-{hi:,}" for t, (lo, hi) in r.items()))
    else:
        print(cmd_leads.__doc__.split(":", 1)[1].strip())
        return 2
    return 0


def cmd_usage(args) -> int:
    """AI token usage: `helios usage [days]` (default 7)."""
    _conf()
    from helios import usage
    days = int(args[0]) if args and str(args[0]).isdigit() else 7
    print(usage.format_summary(days))
    return 0


def cmd_polarion(args) -> int:
    """Polarion, read-only: `helios polarion [status | token <local|server> | projects [local|server]
    | search <project> [query...] [--server] | item <project> <id> [--server]]`. The token is
    typed at a hidden prompt here — never pasted into chat."""
    _conf()
    from helios import polarion
    args = list(args or [])
    inst = "server" if "--server" in args else "local"
    args = [a for a in args if a not in ("--server", "--local")]
    action = args.pop(0).lower() if args else "status"
    try:
        if action == "status":
            print(polarion.format_status(polarion.status()))
        elif action == "token" and args and args[0] in polarion.INSTANCES:
            import getpass
            print(f"Create a personal access token in Polarion ({args[0]}): your avatar > "
                  "My Account > Personal Access Token. Paste it below (nothing will show).")
            polarion.save_token(args[0], getpass.getpass("token: "))
            print(f"Saved to config/secrets.toml [polarion] {args[0]}_token.")
            print(polarion.format_status([r for r in polarion.status() if r["instance"] == args[0]]))
        elif action == "projects":
            print(polarion.format_projects(polarion.projects(args[0] if args else inst)))
        elif action == "search" and args:
            print(polarion.format_items(polarion.search(inst, args[0], " ".join(args[1:]))))
        elif action == "item" and len(args) >= 2:
            print(polarion.format_item(polarion.item(inst, args[0], args[1])))
        else:
            print(cmd_polarion.__doc__.split(":", 1)[1].strip())
            return 2
    except (polarion.PolarionError, ValueError) as e:
        print(e)
        return 1
    return 0


def cmd_gmail(args) -> int:
    """Gmail: `helios gmail [status | setup <client.json> | login | logout | business [list | add
    <email|@domain> | remove <x>] | inbox [query...] | check | drafts | show <n> | send <n> |
    discard <n>]`. Helios drafts replies to business contacts only; nothing is sent without you."""
    conf = _conf()
    from helios import gmail, jobs
    args = list(args or [])
    action = args.pop(0).lower() if args else "status"
    try:
        if action == "status":
            print(gmail.status_text())
        elif action == "setup" and args:
            gmail.setup_client(" ".join(args).strip('"'))
            print("OAuth client saved to config/secrets.toml [gmail]. You can delete the downloaded "
                  "file now.\nNext: helios gmail login")
        elif action == "login":
            c = conf.provider_cfg("gmail")
            if not (c.get("client_id") and c.get("client_secret")):
                print("Not ready to sign in yet: no Google client saved. Download the 'Desktop app' client JSON "
                      "from Google Cloud, then run: helios gmail setup <path-to-file.json>  "
                      "(tip: type the command, then drag the file into this window).")
                return 1
            print("Opening Google sign-in in your browser — sign in and allow access "
                  "(read, draft and send; never permanent delete)...")
            me = gmail.login(open_browser=None)
            print(f"Connected as {me}.")
            if not jobs.get("gmail_replies"):
                every = str(gmail.cfg().get("check_every") or "every 30m")
                jobs.add("gmail_replies", every, name="gmail_replies", source="gmail login")
                print(f"Scheduled: check for client emails {every} (helios jobs to change).")
            print("Add your clients:  helios gmail business add client@acme.com   (or @acme.com)")
        elif action == "logout":
            gmail.logout()
            print("Signed out and the Google token revoked.")
        elif action == "business":
            sub = args.pop(0).lower() if args else "list"
            if sub == "add" and args:
                print(f"Business contact added: {gmail.add_business(args[0])}")
            elif sub == "remove" and args:
                print("Removed." if gmail.remove_business(args[0]) else
                      "Not in your list (entries from settings.toml / leads are edited there).")
            else:
                items = gmail.business_entries()
                print("\n".join(f"- {k}  ({v})" for k, v in sorted(items.items()))
                      or "No business contacts yet — helios gmail business add client@acme.com")
        elif action == "inbox":
            print(gmail.format_messages(gmail.search(" ".join(args) or "in:inbox", 15)))
        elif action == "check":
            print("Checking unread mail from business contacts...")
            out = gmail.check()
            print(f"{len(out['drafted'])} reply draft(s), {out['skipped']} skipped.")
            for e in out["errors"]:
                print(f"  error: {e}")
            if out["drafted"]:
                print("\n" + gmail.format_pending(out["drafted"]))
        elif action == "drafts":
            print(gmail.format_pending(gmail.pending()))
        elif action == "show" and args:
            print(gmail.format_pending([gmail._pick(args[0])], verbose=True))
        elif action == "send" and args:
            d = gmail._pick(args[0])
            print(gmail.format_pending([d], verbose=True))
            print("(If you edited it in Gmail, your edited version is what gets sent.)")
            if input(f"Send this reply to {d['to']}? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Not sent.")
                return 0
            r = gmail.send_draft(args[0])
            print(f"Sent to {', '.join(r['recipients'])}.")
        elif action == "discard" and args:
            d = gmail.discard_draft(args[0])
            print(f"Discarded the draft to {d['to']}.")
        else:
            print(cmd_gmail.__doc__.split(":", 1)[1].strip())
            return 2
    except (gmail.GmailError, jobs.JobError, ValueError) as e:
        print(e)
        return 1
    return 0


def cmd_prospects(args) -> int:
    """Business prospecting: `helios prospects [list [STATUS|A|B|C] | show <id> | run [area] |
    scan <area> | research <id> | audit <url> | proposal <id> | approve <id> | send <id> | reject <id> |
    archive <id> | gmail <id> | sent <id> | status <id> REPLIED|INTERESTED|NOT_INTERESTED|CLOSED |
    sync | coverage]`. `list needs_pricing` shows quotes waiting for your rate card.
    Helios researches and drafts; nothing is sent until YOU read it and confirm (`send <id>`)."""
    _conf()
    from helios.prospecting import engine, outreach, store
    args = list(args or [])
    action = args.pop(0).lower() if args else "list"

    def pid() -> int:
        if not args or not args[0].lstrip("#").isdigit():
            raise store.StatusError("give a prospect number, e.g. `helios prospects show 12`")
        return int(args[0].lstrip("#"))
    try:
        if action == "list":
            f = args[0].upper() if args else ""
            if f in ("NEEDS_PRICING", "NEEDS-PRICING"):
                print(engine.format_list(engine.needs_pricing()))
                return 0
            kw = {"priority": f} if f in ("A", "B", "C") else ({"status": f} if f else {})
            print(engine.format_list(store.list_prospects(limit=40, **kw)))
        elif action == "show":
            p = store.get(pid())
            print(engine.format_prospect(p, verbose=True) if p else "No such prospect.")
        elif action in ("run", "scan"):
            area = " ".join(args) or None
            print("Searching OpenStreetMap and auditing websites (a few minutes)...")
            rep = engine.run(area=area, max_research=0 if action == "scan" else None)
            for s in rep["scans"]:
                print(f"  {s['area']}: {s['cells_scanned']} cell(s), {s['candidates']} businesses, {s['new']} new")
            print(f"  researched {rep['researched']}, qualified {rep['qualified']}, drafted {rep['drafted']} "
                  f"({rep['seconds']}s)")
            for e in rep["errors"][:5]:
                print(f"  ! {e}")
            if not rep["scans"] and not area:
                print("  (no areas configured — add [prospecting] areas in settings.toml, or give one: "
                      "helios prospects run \"Mehdipatnam, Hyderabad\")")
        elif action == "research":
            print(engine.format_prospect(engine.research(pid()), verbose=True))
        elif action == "audit" and args:
            from helios.prospecting import audit, scoring
            fake = {"name": args[0], "website": args[0], "category": args[1] if len(args) > 1 else ""}
            fake.update(audit.audit_prospect(fake))
            sc = scoring.score(fake)
            print(f"{fake.get('website_status')} · website {sc['website_score']}/5 · AI {sc['ai_score']}/5 · "
                  f"{sc['reasons']['package']}")
            for k in ("website", "ai"):
                for r in sc["reasons"][k]:
                    print(f"  - {r['factor']}: {r['detail']}")
        elif action == "approve":
            p = store.get(pid())
            if not p:
                raise store.StatusError("no such prospect")
            print(engine.format_prospect(p, verbose=True))
            d = p.get("draft") or {}
            how = "email to" if d.get("channel", "email") == "email" else "call notes for"
            if input(f"\nApprove this outreach ({how} {d.get('to') or 'no contact'})? Nothing is sent now. [y/N] "
                     ).strip().lower() not in ("y", "yes"):
                print("Not approved.")
                return 0
            store.approve(p["id"], by="you (CLI)")
            print("Approved. Next: `helios prospects send {0}` sends it from your Gmail, or "
                  "`helios prospects gmail {0}` puts it in your Gmail drafts to send yourself.".format(p["id"]))
        elif action == "send":
            p = store.get(pid())
            if not p:
                raise store.StatusError("no such prospect")
            d = p.get("draft") or {}
            if d.get("channel", "email") != "email":
                raise store.StatusError("that one is call notes (phone only) — call them yourself")
            print(f"To: {d.get('to')}\nSubject: {d.get('subject')}\n\n{outreach._final_body(d.get('body', ''))}\n")
            if input("Send this email from your Gmail now? Type send: ").strip().lower() != "send":
                print("Not sent.")
                return 0
            p = outreach.send_email(p["id"], by="you (CLI)")
            print(f"Sent. {p['name']} is now CONTACTED ({p['contact_log'][-1].get('evidence', '')}).")
        elif action in ("reject", "archive"):
            print(engine.format_prospect(store.set_status(pid(), action.upper() + "ED" if action == "reject" else "ARCHIVED")))
        elif action == "proposal":
            from helios.prospecting import proposal
            p = store.get(pid())
            if not p:
                raise store.StatusError("no such prospect")
            res = proposal.write(p)
            print(res["text"])
            print(f"\n({res['status']}: {res['path']} — edit it in Obsidian; Helios never sends it)")
        elif action == "gmail":
            d = outreach.to_gmail_draft(pid())
            print(f"In your Gmail drafts (to {d['to']}). Send it from Gmail; Helios notices it in Sent mail "
                  "(`helios prospects sync`).")
        elif action == "sent":
            p = store.get(pid())
            if not p:
                raise store.StatusError("no such prospect")
            d = p.get("draft") or {}
            channel = d.get("channel", "email")
            verb = "sent the approved email to" if channel == "email" else "called / contacted"
            if input(f"Confirm YOU {verb} {d.get('to') or p.get('email') or p.get('phone')}? [y/N] "
                     ).strip().lower() not in ("y", "yes"):
                print("Not recorded.")
                return 0
            store.record_contact(p["id"], channel=f"{channel} (by you)",
                                 evidence=f"confirmed by you in the CLI at {store.now()}", by="you (CLI)")
            print("Recorded as CONTACTED.")
        elif action == "status" and len(args) >= 2:
            print(engine.format_prospect(store.set_status(pid(), args[1])))
        elif action == "sync":
            done = outreach.sync_sent()
            print(f"{len(done)} approved email(s) found in your Sent mail → CONTACTED." if done
                  else "Nothing new in Sent mail (or Gmail isn't connected).")
        elif action == "coverage":
            print(engine.format_coverage(store.coverage(" ".join(args) or None)))
        else:
            print(cmd_prospects.__doc__.split(":", 1)[1].strip())
            return 2
    except store.StatusError as e:
        print(e)
        return 1
    return 0


def cmd_security(args) -> int:
    """Security self-check: `helios security` — is every protection in place? Read-only."""
    _conf()
    from helios import security
    checks = security.self_check()
    print("HELIOS SECURITY CHECK\n")
    print(security.format_checks(checks))
    print("\nDetails: docs/HELIOS_SECURITY.md")
    return 1 if any(s == "fail" for _, s, _ in checks) else 0


def cmd_jobs(args) -> int:
    """Scheduled jobs: `helios jobs [list | add <type> "<schedule>" [--project P] [--topics a,b]
    [--days N] [--name N] | enable <job> | disable <job> | remove <job> | run <job> |
    history [job]]`. Types: project_health, research, learn, morning_briefing, night_mode.
    Schedules: 'daily 07:30', 'weekdays 09:00', 'weekly mon 09:00', 'hourly', 'every 30m',
    'every 2h', 'once 2026-10-02T09:00'."""
    _conf()
    from helios import jobs
    args = list(args or [])
    action = args.pop(0).lower() if args else "list"

    def opt(flag):
        if flag in args:
            i = args.index(flag)
            v = args[i + 1] if i + 1 < len(args) else ""
            del args[i:i + 2]
            return v
        return None

    try:
        if action == "list":
            print(jobs.format_jobs())
        elif action == "add" and len(args) >= 2:
            name, project, topics, days = opt("--name"), opt("--project"), opt("--topics"), opt("--days")
            a = {"project": project, "days": int(days) if days else None,
                 "topics": [t.strip() for t in topics.split(",") if t.strip()] if topics else None}
            j = jobs.add(args[0], " ".join(args[1:]), name=name, args=a)
            print(f"Added #{j['id']} {j['name']} — next run {jobs._when(j['next_run'])}")
        elif action in ("enable", "disable") and args:
            j = jobs.set_enabled(" ".join(args), action == "enable")
            print(f"{j['name']}: {'on' if j['enabled'] else 'off'} · next: {jobs._when(j['next_run'])}")
        elif action == "remove" and args:
            print(f"Removed {jobs.remove(' '.join(args))['name']}.")
        elif action == "run" and args:
            print("Running now...")
            r = jobs.run_now(" ".join(args))
            print(f"{r['job']}: {r['status']} — {r['summary']}")
        elif action == "history":
            print(jobs.format_history(jobs.history(" ".join(args) or None)))
        else:
            print(cmd_jobs.__doc__.split(":", 1)[1].strip())
            return 2
    except jobs.JobError as e:
        print(f"Error: {e}")
        return 1
    return 0


def cmd_briefing(args) -> int:
    """Morning briefing: `helios briefing [--spoken] [--fresh] [YYYY-MM-DD]`. --spoken prints the
    short read-aloud version; --fresh rebuilds today's from the latest results."""
    _conf()
    from helios import briefing
    args = list(args or [])
    day = next((a for a in args if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a)), None)
    if "--fresh" in args:
        out = briefing.prepare()
        print(out["spoken"] if "--spoken" in args else out["text"])
        print(f"(saved: {out['path']})")
        return 0
    print(briefing.latest_text(day, spoken_version="--spoken" in args))
    return 0


def cmd_reports(args) -> int:
    """Executive reports: `helios reports [list | morning | midday | eod | night | weekly [--deliver] |
    snooze <hours>]`. A kind prints that report now (--deliver also saves + sends it on your channels);
    `snooze 0` cancels a snooze. Every number comes from Helios's records."""
    _conf()
    from helios import briefing, executive
    args = list(args or [])
    action = args.pop(0).lower() if args else "list"
    if action == "list":
        rows = executive.reports(limit=20)
        for r in rows:
            print(f"{r['created'][:16]}  {r['kind']:<8} {r['summary'][:90]}")
        print("" if rows else "No reports yet.")
    elif action == "morning":
        print(briefing.latest_text(spoken_version="--spoken" in args))
    elif action in executive.KINDS:
        if "--deliver" in args:
            res = executive.deliver_report(action)
            print(res["report"]["text"])
            print(f"\n({res['status']}" + (f": {res['saved']['path']}" if res.get("saved") else "") + ")")
        else:
            rep = executive.build(action)
            print(rep["spoken"] if "--spoken" in args else rep["text"])
    elif action == "snooze" and args:
        h = float(args[0])
        until = executive.snooze(h)
        print("Snooze cancelled." if h <= 0 else f"Non-critical notifications held until {until:%H:%M}.")
    else:
        print(cmd_reports.__doc__.split(":", 1)[1].strip())
        return 2
    return 0


def cmd_events(args) -> int:
    """Notification events: `helios events [all | ack <id...> | ack all]` (default: unreviewed)."""
    _conf()
    from helios import executive
    args = list(args or [])
    action = args.pop(0).lower() if args else "unacked"
    if action == "ack":
        n = executive.acknowledge(None if args == ["all"] else args)
        print(f"Marked {n} event(s) reviewed.")
        return 0
    evs = executive.events(unacked=action != "all", limit=50)
    for e in evs:
        print(f"{e['id']}  [{e['severity']:<8}] {e['source']}: {e['summary'][:100]}"
              + (f" (x{e['count']})" if e["count"] > 1 else "") + f"  {e['state']}"
              + ("  reviewed" if e["acknowledged"] else ""))
    print("" if evs else "Nothing unreviewed.")
    return 0


def cmd_calling(args) -> int:
    """Personal phone briefings (your own number only, one-way): `helios calling [status | setup |
    number <+E164...> | on | off | test | log | cancel [id]]`. setup asks for the Twilio account SID,
    auth token and Twilio number at a hidden prompt (saved to secrets.toml); test makes ONE real call
    to your number after you confirm."""
    _conf()
    from helios import calling, conf
    args = list(args or [])
    action = args.pop(0).lower() if args else "status"
    try:
        if action == "status":
            st = calling.status()
            print(f"Phone briefings: {'READY' if st['ready'] else 'not ready'} (enabled={st['enabled']}, "
                  f"provider={'ok' if st['provider'] else 'missing'}, numbers={', '.join(st['numbers']) or 'none'})")
            for r in st["reasons"]:
                print(f"  - {r}")
            for c in calling.calls(10, upcoming=True):
                print(f"  upcoming #{c['id']} {c['due'][:16]} - {c['reason']}")
            print(f"  {st['two_way_note']}")
        elif action == "provider" and args and args[0].lower() in ("telegram", "twilio"):
            calling.set_option("provider", args[0].lower())
            print(f"Briefings now go by {'Telegram voice message' if args[0].lower() == 'telegram' else 'Twilio phone call'}."
                  " Run `helios calling test` before `helios calling on`.")
        elif action == "setup" and calling.provider() == "telegram":
            return cmd_telegram(["setup"])
        elif action == "setup":
            import getpass
            print("Copy each value from the Twilio console (Account info box) and paste it at its prompt.")
            print("Nothing you type or paste will show - press Enter after each one.")
            sid = getpass.getpass("Account SID (starts with AC): ").strip()
            tok = getpass.getpass("Auth token (click 'Show' in the console first): ").strip()
            frm = getpass.getpass("Your Twilio phone number, e.g. +15551234567: ").strip().replace(" ", "").replace("-", "")
            bad = calling.validate_twilio(sid, tok, frm)
            if bad:
                print("Nothing saved - " + "; ".join(bad) + ".")
                print("Tip: copy one value at a time from the Twilio console; don't paste commands here.")
                return 1
            for k, v in (("account_sid", sid), ("auth_token", tok), ("from_number", frm)):
                conf.set_secret("twilio", k, v)
            print(f"Saved to config/secrets.toml [twilio]: SID {sid[:4]}...{sid[-4:]}, token ****{tok[-2:]}, "
                  f"number {calling.mask(frm)}.")
            print("Next: helios calling number +<your number>, then helios calling test.")
        elif action == "number" and args:
            nums = [n.replace(" ", "").replace("-", "") for n in " ".join(args).split(",") if n.strip()]
            calling.set_option("authorized_numbers", nums)
            print(f"Authorized: {', '.join(calling.mask(a) for a in nums)} (Helios will call no other number).")
        elif action in ("on", "off"):
            if action == "on" and not (calling.provider_ready()[0] and calling.verified()):
                print("Can't turn on yet: " + "; ".join(r for r in calling.status()["reasons"] if "is off" not in r))
                return 1
            calling.set_option("enabled", action == "on")
            n = calling.cancel() if action == "off" else 0
            print(f"Phone briefings {action}." + (f" {n} upcoming call(s) cancelled." if n else ""))
        elif action == "test":
            nums = calling.targets()
            if not nums:
                print("Telegram isn't set up yet: helios telegram setup" if calling.provider() == "telegram"
                      else "No authorized number yet: helios calling number +<your number>")
                return 1
            what = "send ONE test voice message to your Telegram" if calling.provider() == "telegram" else \
                f"place ONE real test call to {calling.mask(nums[0])}"
            if input(f"{what[0].upper() + what[1:]} now? Type yes: ").strip().lower() != "yes":
                print("Cancelled.")
                return 0
            if calling.provider() == "telegram":
                print("Recording it in Helios's voice (takes a few seconds)...")
            res = calling.test_call()
            print(f"Test: {res['status']}" + (f" (answered, {res.get('duration', 0)}s)" if res.get("answered") else "")
                  + (f" - {res['detail']}" if res.get("detail") else ""))
            if res["status"] == "completed":
                print("Verified. Turn briefings on with: helios calling on")
            return 0 if res["status"] == "completed" else 1
        elif action == "log":
            for c in calling.calls(20):
                print(f"#{c['id']} {c['due'][:16]} {c['status']:<10} {c['reason'][:60]}"
                      + (f" ({c['detail'][:80]})" if c["detail"] else ""))
        elif action == "cancel":
            print(f"Cancelled {calling.cancel(int(args[0]) if args else None)} call(s).")
        else:
            print(cmd_calling.__doc__.split(":", 1)[1].strip())
            return 2
    except ValueError as e:
        print(e)
        return 1
    return 0


def cmd_telegram(args) -> int:
    """Telegram (your own bot, only you): `helios telegram [status | setup | test]`. setup takes the
    bot token at a hidden prompt and finds your chat when you press Start in the bot; it enables
    voice briefings and texting Helios from your phone (only your Telegram account is accepted)."""
    _conf()
    import getpass
    from helios import calling, channels, conf
    args = list(args or [])
    action = args.pop(0).lower() if args else "status"
    if action == "status":
        token, chat = channels.telegram_target()
        print(f"Telegram: {'set up' if token and chat else 'not set up (helios telegram setup)'}")
        print(f"Briefings go by: {calling.provider()}")
    elif action == "setup":
        print("1. In Telegram, open @BotFather and send /newbot. Name it e.g. 'Helios'; the username must end in 'bot'.")
        print("   Use a NEW bot just for Helios (not the one Claude Code Remote uses).")
        print("2. BotFather replies with a token like 123456789:AA... - copy it and paste it below (it won't show).")
        token = getpass.getpass("Bot token: ").strip()
        if not re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", token):
            print("Nothing saved - that doesn't look like a bot token (digits, a colon, then ~35 letters/digits).")
            return 1
        input("3. Now open your new bot in Telegram (the t.me link BotFather gave you), press START, then press Enter here...")
        try:
            chat, name = channels.telegram_find_chat(token)
        except ValueError as e:
            print(f"Nothing saved - {e}")
            return 1
        if input(f"Found your chat: {name or 'unnamed'} (id ending {chat[-3:]}). Is that you? Type yes: ").strip().lower() != "yes":
            print("Nothing saved.")
            return 1
        conf.set_secret("telegram", "token", token)
        conf.set_secret("telegram", "allowed_ids", [chat])
        conf.set_secret("telegram", "chat_id", chat)
        calling.set_option("provider", "telegram")
        print("Saved to config/secrets.toml [telegram]. Only your Telegram account can use this bot.")
        print("Next: helios calling test   (sends one voice message)   then: helios calling on   and restart Helios.")
    elif action == "test":
        ok, detail = channels.telegram_send("Helios: Telegram is connected, sir.")
        print("Sent - check Telegram." if ok else detail)
        return 0 if ok else 1
    else:
        print(cmd_telegram.__doc__.split(":", 1)[1].strip())
        return 2
    return 0


def cmd_signature(args) -> int:
    """Your email signature for outreach: `helios signature [show | setup | image <file> | set <field>
    <value> | clear]`. Fields: name, title, company, phone, email, linkedin, website, location,
    style (light | dark). Stored in config/secrets.toml [signature] (private); images in data/signature/."""
    conf = _conf()
    from helios import email_signature as es
    args = list(args or [])
    action = args.pop(0).lower() if args else "show"
    if action == "show":
        c = es.card()
        if not es.configured():
            print("No signature yet: helios signature setup")
            return 1
        print(es.text(c) + "\n\n— \n" + es.OPT_OUT)
        print(f"\nPhoto/logo: {c['image'] or 'none (helios signature image <file>)'}")
        prev = conf.DATA_DIR / "signature" / "preview.html"
        prev.parent.mkdir(parents=True, exist_ok=True)
        prev.write_text("<!doctype html><meta charset=utf-8><title>Signature preview</title>"
                        "<body style='background:#fff;padding:24px'>"
                        + es.email_html("Hi there,\n\nThis is how your outreach emails will end.\n\n" + es.text(c), preview=True),
                        encoding="utf-8")
        print(f"Preview: {prev}")
    elif action == "setup":
        c = es.card()
        print("Your email signature (press Enter to keep the value in [brackets]).")
        for k, label in (("name", "Full name"), ("title", "Title (e.g. Web & AI Developer)"),
                         ("company", "Business name (optional)"), ("phone", "Mobile (e.g. +91 98765 43210)"),
                         ("email", "Email to show (optional)"), ("linkedin", "LinkedIn profile URL"),
                         ("website", "Website (optional, https://...)"), ("location", "City (optional, e.g. Hyderabad, India)"),
                         ("style", "Look: light or dark")):
            v = input(f"{label} [{c[k]}]: ").strip()
            if v:
                c[k] = v
        bad = es.validate(c)
        if bad:
            print("Nothing saved - " + "; ".join(bad))
            return 1
        for k in es.TEXT_FIELDS + ("style",):
            conf.set_secret("signature", k, c[k] or None)
        print("Saved. Add a photo or logo with: helios signature image <file>   then: helios signature show")
    elif action == "image" and args and args[0].lower() == "none":
        conf.set_secret("signature", "image", None)
        print("Image removed — the signature has no logo/photo now.")
    elif action == "set" and len(args) >= 2 and args[0] in es.TEXT_FIELDS + ("style",):
        c = {**es.card(), args[0]: " ".join(args[1:])}
        bad = es.validate(c)
        if bad:
            print("Not saved - " + "; ".join(bad))
            return 1
        conf.set_secret("signature", args[0], c[args[0]])
        print(f"{args[0]} saved.")
    elif action == "image" and args:
        try:
            path = es.prepare_image(" ".join(args))
        except (ValueError, OSError) as e:
            print(f"Couldn't use that image: {e}")
            return 1
        conf.set_secret("signature", "image", path)
        print(f"Image saved ({path}). Check it with: helios signature show")
    elif action == "clear":
        for k in es.FIELDS:
            conf.set_secret("signature", k, None)
        print("Signature cleared.")
    else:
        print(cmd_signature.__doc__.split(":", 1)[1].strip())
        return 2
    return 0


def cmd_sms(args) -> int:
    """SMS to you and people YOU add (no Gmail needed): `helios sms [status | setup phone|exotel|twilio |
    me <number> | add <name> <number> [--purpose ..] [--consent granted] [--categories a,b] [--no-approval] |
    list | set <name> categories a,b | set <name> quiet 22:00-08:00 | set <name> approval on|off |
    set <name> consent granted|revoked | optout <name> | optin <name> | remove <name> | test [name] |
    send <name> <text...> | pending | approve <id> | cancel [id] | log | on | off]`.
    Categories: critical, antigravity, task_complete, night_mode, morning_briefing, reminders,
    project_alerts, reports. Credentials go in at hidden prompts (secrets.toml), never in chat."""
    conf = _conf()
    import getpass
    import time as _t
    from helios import sms
    args = list(args or [])
    action = args.pop(0).lower() if args else "status"

    def opt(flag, default=None):
        if flag in args:
            i = args.index(flag)
            v = args[i + 1] if i + 1 < len(args) else default
            del args[i:i + 2]
            return v
        return default
    try:
        if action == "status":
            st = sms.status()
            print(f"SMS: {'READY' if st['ready'] else 'not ready'} - enabled={st['enabled']}, provider={st['provider']} "
                  f"({'configured' if st['provider_ready'] else 'not configured'}), your number={st['owner'] or 'not set'}")
            for r in st["reasons"]:
                print(f"  - {r}")
            print("  credentials: " + ", ".join(f"{k}={v}" for k, v in st["credentials"].items()))
            if st["provider"] in ("exotel", "twilio"):
                print("  DLT templates registered: " + (", ".join(k for k, v in st["dlt_templates"].items() if v) or "none"))
        elif action == "setup" and args and args[0] in ("phone", "exotel", "twilio"):
            kind = args[0]
            if kind == "phone":
                print("Install 'SMS Gateway for Android' (github.com/capcom6/android-sms-gateway releases) on your phone,")
                print("turn on Local Server, keep it running. It shows the address, username and password.")
                url = input("Gateway address (e.g. http://192.168.1.23:8080): ").strip().rstrip("/")
                user = input("Username: ").strip()
                pw = getpass.getpass("Password (hidden): ").strip()
                if not (url.startswith(("http://", "https://")) and user and pw):
                    print("Nothing saved (address must start with http:// and all three are needed).")
                    return 1
                for k, v in (("url", url), ("username", user), ("password", pw)):
                    conf.set_secret("sms_gateway", k, v)
            elif kind == "exotel":
                vals = {k: (getpass.getpass(f"{k} (hidden): ") if k in ("api_token",) else input(f"{k}: ")).strip()
                        for k in ("api_key", "api_token", "account_sid", "sender_id", "dlt_entity_id")}
                vals["subdomain"] = input("API host [api.exotel.com]: ").strip() or "api.exotel.com"
                if not all(vals.values()):
                    print("Nothing saved (all fields are needed).")
                    return 1
                for k, v in vals.items():
                    conf.set_secret("exotel", k, v)
            else:
                frm = input("Twilio SMS-capable number (E.164) or Messaging Service SID (MG...): ").strip()
                conf.set_secret("twilio", "messaging_service_sid" if frm.startswith("MG") else "sms_from", frm)
                print("(Account SID / auth token: `helios calling setup` stores them in [twilio].)")
            sms.set_option("provider", kind)
            print(f"Saved. Provider = {kind}. Next: helios sms me +91XXXXXXXXXX, then helios sms test")
        elif action == "me" and args:
            r = sms.get_recipient("me")
            if r:
                sms.remove_recipient(r["id"])
            r = sms.add_recipient("Me", " ".join(args), owner=True, purpose="Helios owner")
            print(f"Your number: {sms.mask(r['phone'])} - categories: {', '.join(r['categories']) or 'none'}")
        elif action == "add" and len(args) >= 2:
            purpose = opt("--purpose", "")
            consent = opt("--consent", "pending")
            cats = [c for c in (opt("--categories", "") or "").split(",") if c]
            noapp = "--no-approval" in args
            args = [a for a in args if a != "--no-approval"]
            name, number = args[0], " ".join(args[1:])
            if consent == "granted" and input(f"Confirm {name} AGREED to receive SMS from Helios? [y/N] ").strip().lower() != "y":
                consent = "pending"
            r = sms.add_recipient(name, number, purpose=purpose, consent=consent, categories=cats,
                                  require_approval=not noapp, consent_note="confirmed by you in the CLI")
            print(f"Added {r['name']} ({sms.mask(r['phone'])}) - consent {r['consent']}, categories "
                  f"{', '.join(r['categories']) or 'none'}, {'needs your approval per message' if r['require_approval'] else 'automatic'}")
        elif action == "list":
            for r in sms.recipients():
                flags = [("OWNER" if r["is_owner"] else f"consent:{r['consent']}"),
                         "OPTED OUT" if r["opted_out"] else "", "" if r["enabled"] else "disabled",
                         "approval" if (r["require_approval"] and not r["is_owner"]) else ""]
                print(f"#{r['id']} {r['name']:<16} {sms.mask(r['phone']):<16} {' '.join(f for f in flags if f):<28} "
                      f"{', '.join(r['categories']) or '-'}")
        elif action == "set" and len(args) >= 3:
            name, what, val = args[0], args[1].lower(), " ".join(args[2:])
            if what == "categories":
                r = sms.update_recipient(name, categories=[c.strip() for c in val.split(",") if c.strip()])
            elif what == "quiet":
                a, _, b = val.partition("-")
                r = sms.update_recipient(name, quiet_start=a.strip(), quiet_end=b.strip())
            elif what == "approval":
                r = sms.update_recipient(name, require_approval=val.lower() in ("on", "yes", "true"))
            elif what == "consent":
                r = sms.update_recipient(name, consent=val.lower(), consent_note="updated by you in the CLI")
            else:
                print("set <name> categories|quiet|approval|consent <value>")
                return 2
            print(f"{r['name']}: categories {', '.join(r['categories']) or 'none'}, consent {r['consent']}")
        elif action in ("optout", "optin") and args:
            r = (sms.opt_out if action == "optout" else sms.opt_in)(" ".join(args))
            print(f"{r['name']}: {'opted out - nothing will be sent' if r['opted_out'] else 'opted back in'}")
        elif action == "remove" and args:
            print("Removed." if sms.remove_recipient(" ".join(args)) else "No such recipient.")
        elif action == "test":
            who = " ".join(args) or "me"
            r = sms.get_recipient(who)
            if not r:
                print("No such recipient (set your number with: helios sms me +91...)")
                return 1
            if input(f"Send ONE real test SMS to {r['name']} ({sms.mask(r['phone'])}) now? Type send: ").strip().lower() != "send":
                print("Not sent.")
                return 0
            res = sms.send_test(r["id"])
            if res["status"] != "QUEUED":
                print(f"Not sent: {res['status']} - {res['reason']}")
                return 1
            sms.tick(only=res["id"])
            for _ in range(10):
                m = next(x for x in sms.messages(200) if x["id"] == res["id"])
                if m["status"] in ("DELIVERED", "FAILED"):
                    break
                _t.sleep(3)
                sms.tick(only=res["id"])
            m = next(x for x in sms.messages(200) if x["id"] == res["id"])
            print(f"Test SMS #{m['id']}: {m['status']} - {m['detail']}")
            return 0 if m["status"] in ("DELIVERED", "SENT_TO_PROVIDER") else 1
        elif action == "send" and len(args) >= 2:
            r = sms.get_recipient(args[0])
            text = " ".join(args[1:])
            if not r:
                print("No such recipient - only people you added can get SMS.")
                return 1
            if input(f"Send to {r['name']} ({sms.mask(r['phone'])}): \"{sms.render('message', text)[1]}\" ? Type send: "
                     ).strip().lower() != "send":
                print("Not sent.")
                return 0
            res = sms.send_now(r["id"], text, origin="you (CLI)")
            print(f"#{res['id']}: {res['status']} {res['reason']}")
        elif action == "pending":
            for m in sms.messages(100, status_in=("APPROVAL_REQUIRED", "QUEUED", "RETRY_SCHEDULED")):
                print(f"#{m['id']} {m['status']:<17} {m['recipient']:<14} {m['category']:<16} {m['body'][:70]}")
        elif action == "approve" and args:
            m = sms.approve(int(args[0]))
            print(f"#{m['id']} approved - queued for {m['recipient']}")
        elif action == "cancel":
            print(f"Cancelled {sms.cancel(int(args[0]) if args else None)} message(s).")
        elif action == "log":
            for m in sms.messages(25):
                print(f"#{m['id']} {m['created'][:16]} {m['status']:<17} {m['recipient']:<12} {m['category']:<15} "
                      f"{(m['detail'] or m['body'])[:70]}")
        elif action == "on":
            st = sms.status()
            if not (st["provider_ready"] and st["owner"]):
                print("Can't turn on yet: " + "; ".join(r for r in st["reasons"] if "is off" not in r))
                return 1
            sms.set_option("enabled", True)
            print("SMS on. Emergency stop any time: helios sms off")
        elif action == "off":
            print(f"SMS OFF. {sms.emergency_off()} pending message(s) cancelled.")
        else:
            print(cmd_sms.__doc__.split(":", 1)[1].strip())
            return 2
    except (sms.SMSError, ValueError) as e:
        print(e)
        return 1
    return 0


def cmd_research(args) -> int:
    """Research: `helios research [topics | run [topic ...] | findings [topic] [--days N] |
    show <id> | keep <id>]`. `keep` copies one finding into memory (findings never go there
    on their own)."""
    _conf()
    from helios import research
    args = list(args or [])
    action = args.pop(0).lower() if args else "findings"
    days = None
    if "--days" in args:
        i = args.index("--days")
        days = float(args[i + 1]) if i + 1 < len(args) else None
        del args[i:i + 2]
    if action == "topics":
        last = research._state().get("last", {})
        for t in research.topics():
            proj = f" (project {t['project']})" if t["project"] else ""
            print(f"- {t['topic']}{proj}: last {last.get(t['topic'].lower(), 'never')[:16]}")
        print(f"\nnext run: {', '.join(t['topic'] for t in research.pick())}")
    elif action == "run":
        names = [" ".join(args)] if args else None
        print("Researching (about a minute or two per topic)...")
        print(research.format_run(research.run(names)))
        print(f"\n(library: {research.library()})")
    elif action == "findings":
        print(research.format_findings(research.findings(" ".join(args) or None, days=days),
                                       verbose=True))
    elif action == "show" and args:
        f = research.get(args[0])
        print(research.format_findings([f], verbose=True) if f else "No such finding.")
    elif action == "keep" and args:
        res = research.keep(args[0])
        print(f"{res['status']}: {res.get('reason') or res['item']['text'][:120]}")
    else:
        print(cmd_research.__doc__.split(":", 1)[1].strip())
        return 2
    return 0


def _app_post(path: str, body: dict, timeout: float = 30) -> dict | None:
    """POST to the running app (local token). None when Helios isn't running or refused."""
    import urllib.request
    if not _is_running():
        return None
    conf = _conf()
    req = urllib.request.Request(conf.BASE_URL + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"X-Auth-Token": conf.auth_token() or "",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except Exception as e:
        print(f"  (Helios didn't accept that: {type(e).__name__})")
        return None


_AI_USAGE = """helios ai - Helios's own AI providers (Antigravity optional)
  status                    engine, local gateway, providers, Antigravity, request stats (default)
  setup <provider>          add a free provider key (hidden prompt): groq gemini mistral cerebras nim github cloudflare
  remove <provider>         delete that key
  test                      live check: one chat + one tool call per profile (records what works)
  bench [trials] [--no-agy] [--no-tools]   latency benchmark: providers vs Antigravity, median/p95
  gateway start|stop|restart|status
  profile auto|fast|smart|general          default profile
  pin <profile>|<provider:model>|auto      pin the live chat to one profile/model (auto = per message)
  engine providers|antigravity|...         which engine runs Helios (restart Helios after)
  antigravity on|off|fallback-on|fallback-off"""


def cmd_ai(args) -> int:
    conf = _conf()
    import getpass
    from helios import ai_admin, ai_bench, ai_gateway, ai_providers, db
    db.init()
    a = args[0].lower() if args else "status"
    rest = args[1:]
    try:
        if a in ("help", "-h", "--help"):
            print(_AI_USAGE)
        elif a == "status":
            s = ai_admin.snapshot(check="--check" in rest)
            g, ag = s["gateway"], s["antigravity"]
            print(f"Engine: {s['engine']}" + ("" if s["engine"] == "providers"
                                              else "   (switch: helios ai engine providers, then helios restart)"))
            print(f"Gateway: {'installed' if g['installed'] else 'NOT installed - ' + g['install_issue']}; "
                  f"{'answering' if g['healthy'] else 'not running'} on 127.0.0.1:{g['port']}"
                  + (f"; bound to {', '.join(g['addresses'])}" if g["addresses"] else ""))
            print(f"Provider keys: {', '.join(g['providers_configured']) or 'none yet (helios ai setup groq)'}")
            print(f"Privacy: {s.get('privacy')}   default profile: {s['default_profile']}   "
                  f"pinned: {s['override'] or 'nothing (auto)'}")
            print(f"Antigravity: {'installed' if ag['installed'] else 'not installed'}, "
                  f"{'enabled' if ag['enabled'] else 'disabled'}, fallback {'ON' if ag['fallback'] else 'off'}")
            for p in s.get("providers", []):
                h = p.get("health") or {}
                state = "up" if h.get("up") else ("down: " + str(h.get("error"))[:80] if h else "not checked")
                cool = f", cooling {p['cooldown_s']}s ({p['cooldown_why']})" if p.get("cooldown_s") else ""
                print(f"  {p['id']}: {state}{cool}")
                for u in (h.get("gateway") or {}).get("providers", []):
                    print(f"     upstream {u.get('id')}: available={u.get('available')} circuit={u.get('circuitState')}")
            st = s.get("stats") or []
            if st:
                print("Helios's own request log (not upstream quotas):")
                for r in st[:8]:
                    print(f"  {r['route']:24} {r['ok']}/{r['requests']} ok  ttft med {r['ttft_median_ms']} ms "
                          f"p95 {r['ttft_p95_ms']} ms  total med {r['total_median_ms']} ms  "
                          f"429s {r['rate_limited']}  timeouts {r['timeouts']}")
            print(s["quota_note"])
        elif a == "setup" and rest:
            pid = rest[0].lower()
            if pid not in ai_gateway.PROVIDER_KEYS:
                print("Providers: " + ", ".join(sorted(ai_gateway.PROVIDER_KEYS)))
                return 2
            print(f"Get a free {pid} key at: {ai_gateway.SIGNUP.get(pid, '')}")
            verdict, why, src = ai_gateway.PRIVACY.get(pid, ("unverified", "", ""))
            print(f"Training terms (checked {ai_gateway.PRIVACY_CHECKED}): {verdict} - {why}")
            print(f"  source: {src}")
            if pid not in ai_gateway.allowed_providers():
                print(f"  With privacy = {ai_providers.cfg().get('privacy')}, Helios will NOT use this key unless you add")
                print(f"  \"{pid}\" to [ai].trusted_providers in config/settings.toml after checking the terms yourself.")
            print("Paste it at the prompt - nothing will show. Never paste keys into a chat.")
            key = getpass.getpass(f"{pid} API key: ").strip()
            why = ai_gateway.validate_key(key)
            if why:
                print(f"Nothing saved - {why}.")
                return 1
            conf.set_secret(ai_gateway.SECRETS_SECTION, ai_gateway.PROVIDER_KEYS[pid][0], key)
            if pid == "cloudflare":
                acct = getpass.getpass("Cloudflare account id (32 hex characters): ").strip().lower()
                if not re.fullmatch(r"[0-9a-f]{32}", acct):
                    print("That account id doesn't look right; the key was saved, run setup again to fix the id.")
                    return 1
                conf.set_secret(ai_gateway.SECRETS_SECTION, "cloudflare_account_id", acct)
            print(f"Saved to config/secrets.toml [{ai_gateway.SECRETS_SECTION}] ({pid} key ****{key[-2:]}).")
            if _app_post("/ai/action", {"action": "gateway", "op": "restart"}) is not None:
                print("Helios's gateway restarted with the new key.")
            print("Next: helios ai test")
        elif a == "remove" and rest:
            pid = rest[0].lower()
            if pid not in ai_gateway.PROVIDER_KEYS:
                print("Providers: " + ", ".join(sorted(ai_gateway.PROVIDER_KEYS)))
                return 2
            conf.set_secret(ai_gateway.SECRETS_SECTION, ai_gateway.PROVIDER_KEYS[pid][0], None)
            _app_post("/ai/action", {"action": "gateway", "op": "restart"})
            print(f"Removed the {pid} key.")
        elif a == "gateway":
            op = (rest[0].lower() if rest else "status")
            if op == "status":
                print(json.dumps(ai_gateway.gateway().status(), indent=2))
            elif _is_running():
                print(json.dumps(_app_post("/ai/action", {"action": "gateway", "op": op}), indent=2))
            else:
                print("Helios isn't running; the gateway is started by Helios (or by `helios ai test`).")
        elif a == "test":
            g = ai_gateway.gateway()
            started = False
            if not ai_gateway.healthy():
                if not ai_gateway.configured():
                    print("No provider keys yet. Add one first: helios ai setup groq")
                    return 1
                print("Starting the local gateway for this test...")
                if not g.start():
                    print(f"Gateway didn't start: {g.error}")
                    return 1
                started = True
            try:
                mgr = ai_providers.manager()
                for pid, h in mgr.health_check().items():
                    print(f"{pid}: {'reachable, ' + str(h.get('models')) + ' models' if h.get('up') else 'DOWN ' + str(h.get('error'))}")
                bad = 0
                for prof in ("fast", "general", "smart"):
                    for pid, mdl in mgr.routes(prof):
                        r = ai_bench.probe(mgr, f"{pid}:{mdl}")
                        c, t = r["chat"], r["tool"]
                        bad += (not c["ok"]) + (not t["ok"])
                        print(f"  {prof:8} {pid}:{mdl}")
                        print(f"     chat  {'OK ' if c['ok'] else 'FAIL'} ttft {c['ttft_ms']} ms, total {c['total_ms']} ms"
                              f"  via {c['upstream'] or '-'}  {c['error'] or ''}")
                        print(f"     tools {'OK ' if t['ok'] else 'FAIL'} total {t['total_ms']} ms  via {t['upstream'] or '-'}"
                              f"  {t['error'] or ''}")
                print("All checks passed." if not bad else f"{bad} check(s) failed - see above (logs/ai.log).")
                return 0 if not bad else 1
            finally:
                if started:
                    g.stop()
        elif a == "bench":
            trials = next((int(x) for x in rest if x.isdigit()), 5)
            g = ai_gateway.gateway()
            started = False
            if not ai_gateway.healthy() and ai_gateway.configured() and g.start():
                started = True
            try:
                routes = [r for p in ("fast", "smart") for r in ai_providers.cfg()["profiles"][p]["route"][:1]]
                if not ai_gateway.healthy():
                    print("Gateway not running (no keys?) - provider trials will fail and be reported as failures.")
                print(f"Benchmark: {trials} trials each; routes {', '.join(routes)}"
                      + ("" if "--no-agy" in rest else " + Antigravity"))
                res = ai_bench.bench(routes=routes, trials=trials, agy="--no-agy" not in rest,
                                     tools="--no-tools" not in rest)
            finally:
                if started:
                    g.stop()
            print("\nSummary (median / p95, ms):")
            for s in res["summary"]:
                print(f"  {s['engine']:11} {s['route'][:22]:22} {s['kind']:13} {s['phase']:4} n={s['trials']} "
                      f"ok={s['success_rate']:.0%}  ttft {s['ttft_median_ms']}/{s['ttft_p95_ms']}  "
                      f"total {s['total_median_ms']}/{s['total_p95_ms']}  {', '.join(s['upstreams'])[:40]}")
            print(f"Saved: {res['file']}")
        elif a == "profile" and rest:
            print(ai_admin.act({"action": "default_profile", "profile": rest[0].lower()}))
        elif a == "pin" and rest:
            v = rest[0]
            if v.lower() in ("auto", "fast", "smart", "general"):
                print(ai_admin.act({"action": "override", "profile": v.lower()}))
            else:
                print(ai_admin.act({"action": "override", "model": v}))
        elif a == "engine" and rest:
            print(ai_admin.act({"action": "engine", "engine": rest[0].lower()}))
            print("Restart Helios to switch: helios restart")
        elif a == "antigravity" and rest:
            m = {"on": {"enabled": True}, "off": {"enabled": False},
                 "fallback-on": {"fallback": True}, "fallback-off": {"fallback": False}}.get(rest[0].lower())
            if not m:
                print(_AI_USAGE)
                return 2
            print(ai_admin.act({"action": "antigravity", **m})["antigravity"])
        else:
            print(_AI_USAGE)
            return 2
    except ValueError as e:
        print(f"Error: {e}")
        return 1
    return 0


_COMMANDS = {
    "onboard": cmd_onboard, "setup": cmd_onboard,
    "ai": cmd_ai,
    "start": cmd_start, "stop": cmd_stop, "restart": cmd_restart,
    "update": cmd_update,
    "status": cmd_status, "where": cmd_where, "uninstall": cmd_uninstall,
    "gemini-login": cmd_gemini_login,
    "voice-check": cmd_voice_check,
    "memory": cmd_memory,
    "learn": cmd_learn,
    "projects": cmd_projects,
    "night": cmd_night,
    "research": cmd_research,
    "briefing": cmd_briefing,
    "mcp": cmd_mcp,
    "jobs": cmd_jobs,
    "security": cmd_security,
    "leads": cmd_leads,
    "usage": cmd_usage,
    "polarion": cmd_polarion,
    "gmail": cmd_gmail,
    "prospects": cmd_prospects,
    "reports": cmd_reports,
    "events": cmd_events,
    "calling": cmd_calling,
    "telegram": cmd_telegram,
    "signature": cmd_signature,
    "sms": cmd_sms,
}

_USAGE = ("Helios - usage: helios <command>\n"
          "  onboard   run the setup wizard (connect a brain, voice, apps)\n"
          "  start     launch Helios in the background\n"
          "  stop      ask Helios to quit\n"
          "  restart   stop, then start\n"
          "  ai        AI providers: status / setup <provider> / test / bench / pin / engine (Antigravity optional)\n"
          "  update    update to the latest code, keeping venv/data/settings, then restart\n"
          "  status    is Helios running?\n"
          "  where     print the install folder\n"
          "  gemini-login  sign Helios's Gemini brain into your Google account\n"
          "  voice-check   check mic/speaker, TTS, speech-to-text and wake word (--speak to hear it)\n"
          "  memory        list / search / forget what Helios remembers\n"
          "  learn         learn lessons from today's conversations; review / approve / reject\n"
          "  projects      list / add / changes / check / health of your configured projects\n"
          "  night         Night Mode: status / run now / last report / on / off\n"
          "  research      research topics / run now / findings / keep one in memory\n"
          "  briefing      today's morning briefing (--spoken for the read-aloud version)\n"
          "  mcp           public MCP server for other apps: config snippet / tools / call log\n"
          "  jobs          scheduled jobs: list / add / enable / disable / remove / run / history\n"
          "  security      security self-check: is every protection in place?\n"
          "  leads         worldwide paid-work leads with price ranges: list / show / won / run\n"
          "  usage         AI tokens used per day and what for\n"
          "  polarion      read-only Polarion (local + server): status / token / projects / search / item\n"
          "  gmail         Gmail: setup / login / business contacts / inbox / reply drafts / send\n"
          "  prospects     local businesses needing a website/AI: run / list / show / approve / sent / coverage\n"
          "  reports       executive reports: midday / eod / night / weekly now, history, snooze\n"
          "  events        notification events (urgent / high / digest); ack when reviewed\n"
          "  calling       spoken briefings to YOU (Telegram voice or Twilio call): test / on / off / log / cancel\n"
          "  telegram      your own Helios bot: setup / test / status\n"
          "  signature     your email signature for outreach: setup / image / show\n"
          "  sms           SMS to you + people you add (phone gateway / Exotel / Twilio): setup / me / add / test / on / off\n"
          "  uninstall remove Helios (folder, task, PATH); --purge also deletes vault + caches")


def main() -> int:
    cmd = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    fn = _COMMANDS.get(cmd)
    if not fn:
        print(_USAGE)
        return 0 if cmd in ("", "help", "-h", "--help") else 2
    return fn(sys.argv[2:])


if __name__ == "__main__":
    sys.exit(main())
