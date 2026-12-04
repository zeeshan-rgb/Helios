/* ============================================================================
   Helios dashboard (docs/HELIOS_DASHBOARD_UI.md). Loaded after app.js and reuses
   its helpers (g, jfetch, esc, fmtTok, sendMessage, openDrawer, …).

   Data honesty: every value here comes from /dashboard/* (helios/dashboard.py) or
   live SSE events. Nothing is hard-coded or estimated; a missing source renders
   as an empty state or "not exposed", never as a made-up number.
   ============================================================================ */
(() => {
  "use strict";
  const e = v => esc(String(v ?? ""));
  const $ = sel => document.querySelector(sel);

  let summary = null, limitsData = null, biz = [], selId = null;
  const robot = { voice: null, followup: false, busy: false, conn: true, wake: null, wakeReason: "", level: 0, levelAt: 0 };
  let lastModel = "", refreshTimer = 0;

  // ------------------------------------------------------------------ helpers
  async function getJSON(path) {
    const r = await jfetch(path);
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }
  async function postJSON(path, body) {
    const r = await jfetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    let data = {}; try { data = await r.json(); } catch {}
    if (!r.ok) throw new Error(data.error || data.message || "HTTP " + r.status);
    return data;
  }
  function openUrl(u) {
    if (!/^https?:\/\//i.test(u || "")) return;
    jfetch("/open", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url: u }) })
      .catch(() => window.open(u, "_blank"));
  }
  function toast(text, cls) {
    const t = document.createElement("div");
    t.className = "toast " + (cls || ""); t.textContent = text;
    g("toasts").appendChild(t);
    setTimeout(() => t.remove(), 6500);
  }
  function parseIso(iso) { const d = iso ? new Date(String(iso).replace(" ", "T")) : null; return d && !isNaN(d) ? d : null; }
  function ago(iso) {
    const d = parseIso(iso); if (!d) return "";
    const s = (Date.now() - d.getTime()) / 1000;
    if (s < 0) return "in " + until(d);
    if (s < 60) return "just now";
    if (s < 3600) return Math.round(s / 60) + "m ago";
    if (s < 86400) return Math.round(s / 3600) + "h ago";
    if (s < 86400 * 30) return Math.round(s / 86400) + "d ago";
    return d.toLocaleDateString(undefined, { day: "numeric", month: "short" });
  }
  function until(d) { const m = Math.round((d - Date.now()) / 60000); return m < 60 ? m + "m" : m < 1440 ? Math.round(m / 60) + "h" : Math.round(m / 1440) + "d"; }
  function when(iso) {
    const d = parseIso(iso); if (!d) return "";
    const t = d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
    const today = new Date(); const tm = new Date(today.getTime() + 86400000);
    if (d.toDateString() === today.toDateString()) return t;
    if (d.toDateString() === tm.toDateString()) return "Tmrw " + t;
    return d.toLocaleDateString(undefined, { weekday: "short" }) + " " + t;
  }
  function hm(iso) { const d = parseIso(iso); return d ? d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }) : "—"; }
  const narrow = () => window.matchMedia("(max-width: 1279px)").matches;
  const tiny = () => window.matchMedia("(max-width: 1023px)").matches;
  const STATUS_LABEL = { DRAFTED: "To approve", QUALIFIED: "Qualified", APPROVED: "Approved", CONTACTED: "Contacted",
    REPLIED: "Replied", INTERESTED: "Interested", NOT_INTERESTED: "Not interested", CLOSED: "Closed",
    REJECTED: "Rejected", ARCHIVED: "Archived", NEW: "New", RESEARCHED: "Researched",
    PROPOSAL_ACCEPTED: "Proposal accepted", WON: "Won", LOST: "Lost" };
  const CONTACTED = ["CONTACTED", "REPLIED", "INTERESTED", "NOT_INTERESTED", "CLOSED", "PROPOSAL_ACCEPTED", "WON", "LOST"];

  // ------------------------------------------------------------------ views + drawers
  function showView(v) {
    document.body.dataset.view = v;
    g("vw_home").classList.toggle("on", v === "home"); g("vw_home").setAttribute("aria-selected", v === "home");
    g("vw_chat").classList.toggle("on", v === "chat"); g("vw_chat").setAttribute("aria-selected", v === "chat");
    if (v === "chat") setTimeout(() => { chat.scrollTop = chat.scrollHeight; }, 0);
  }
  function updCount() {
    const n = chat.querySelectorAll(".msg.user").length;
    const c = g("chatcount"); c.textContent = n; c.classList.toggle("hidden", !n);
  }
  function setNav(id) { document.querySelectorAll(".navi").forEach(b => b.classList.toggle("on", b.dataset.nav === id)); }
  function closeOverlays() {
    document.body.classList.remove("side-open", "rp-open");
    g("sidescrim").classList.add("hidden");
  }
  function openRp() { if (narrow()) { document.body.classList.add("rp-open"); g("sidescrim").classList.remove("hidden"); } }
  g("vw_home").addEventListener("click", () => { showView("home"); setNav("home"); });
  g("vw_chat").addEventListener("click", () => showView("chat"));
  g("sidetoggle").addEventListener("click", () => { document.body.classList.add("side-open"); g("sidescrim").classList.remove("hidden"); });
  g("rptoggle").addEventListener("click", () => { document.body.classList.add("rp-open"); g("sidescrim").classList.remove("hidden"); });
  g("rpclose").addEventListener("click", closeOverlays);
  g("sidescrim").addEventListener("click", closeOverlays);
  document.addEventListener("keydown", ev => { if (ev.key === "Escape") closeOverlays(); });
  g("cmdmic").addEventListener("click", () => micbtn.click());
  // When the drawer closes, the nav highlight returns to the workspace.
  new MutationObserver(() => { if (!drawer.classList.contains("open")) setNav("home"); })
    .observe(drawer, { attributes: true, attributeFilter: ["class"] });

  function infoPane(title, html) {
    openDrawer("infoview", title);
    g("infobody").innerHTML = `<div class="infopane">${html}</div>`;
    return g("infobody");
  }

  // ------------------------------------------------------------------ command bar status
  function setCmdStatus(s, text) { const el = g("cmdstatus"); el.dataset.s = s; el.textContent = text; }
  let errTimer = 0;

  // ------------------------------------------------------------------ robot (real state)
  function wakeName(w) {
    if (!w) return "";
    const base = String(w).split(/[\\/]/).pop().replace(/\.onnx$/i, "");
    return base.replace(/_/g, " ");
  }
  function robotView() {
    const v = robot.voice, eng = summary && summary.engine;
    if (!robot.conn) return ["error", "Helios server unreachable"];
    if (v === "listening") return robot.followup ? ["followup", "Waiting for follow-up..."] : ["listening", "Listening..."];
    if (v === "dictation") return ["listening", "Dictation — speak now"];
    if (v === "speaking") return ["speaking", "Speaking..."];
    if (v === "permission") return ["processing", "Waiting for your approval…"];
    if (v === "thinking" || robot.busy) return ["processing", "Processing..."];
    if (eng && eng.engine === "antigravity" && eng.ok === false) return ["error", "Antigravity unavailable"];
    if (v === "off") return ["muted", "Microphone muted"];
    if (v === "disabled") return ["muted", "No microphone found"];
    if (v === "dormant") return ["muted", "Asleep — double-clap to wake"];
    return ["idle", "Online & Ready"];
  }
  function renderRobot() {
    const card = g("robotcard");
    const [st, text] = robotView();
    card.dataset.state = st;
    g("rstatus").textContent = text;
    const eng = summary && summary.engine;
    card.title = eng && eng.engine === "antigravity" && eng.ok === false ? "Antigravity check: " + (eng.detail || "failed") : "";
    const s = summary && summary.voice, v = robot.voice;
    let mic = "Mic: checking…";
    if (s) {
      if (!s.enabled) mic = "Mic: voice is off in settings";
      else if (!s.daemon && !v) mic = "Mic: voice daemon not running";
      else if (v === "off") mic = "Mic: muted — the mic button or a double-clap turns it on";
      else if (v === "disabled") mic = "Mic: no microphone found";
      else if (v === "dormant") mic = "Mic: listening only for a double clap (or Ctrl+Alt+J)";
      else if (["listening", "speaking", "dictation", "permission"].includes(v)) mic = "Mic: live";
      else mic = "Mic: on";
    }
    g("rmic").textContent = mic; g("rmic").title = mic;
    const name = wakeName(robot.wake != null ? robot.wake : s && s.wake_word);
    const ready = robot.wake != null ? !robot.wakeReason : (s ? s.wake_ready : null);
    const reason = robot.wake != null ? robot.wakeReason : (s && s.wake_reason) || "";
    let wake = "Wake word: checking…";
    if (s) {
      if (!name) wake = "Wake word: none set (double-clap still works)";
      else if (ready === true) wake = `Wake word: “${name}” · ready`;
      else if (ready === false) wake = `Wake word unavailable — ${reason || "not loaded"}`;
      else wake = `Wake word: “${name}” · status shown once voice starts`;
    }
    g("rwake").textContent = wake; g("rwake").title = wake;
    // Speaking mouth follows the real TTS level when the daemon sends one.
    const live = st === "speaking" && Date.now() - robot.levelAt < 600;
    card.classList.toggle("lvl", live);
    card.style.setProperty("--lvl", live ? robot.level.toFixed(3) : "0");
  }

  // ------------------------------------------------------------------ hooks from app.js
  window.Dash = {
    onBubble() { showView("chat"); setTimeout(updCount, 0); },   // after app.js appends the bubble
    onClear() { showView("home"); updCount(); },
    onBusy(on, label) {
      robot.busy = on;
      if (on) { clearTimeout(errTimer); setCmdStatus("busy", label || "Working…"); }
      else if (g("cmdstatus").dataset.s !== "error") setCmdStatus("ready", "Ready");
      if (!on) scheduleRefresh(1500);   // a finished turn may have changed business data
      renderRobot();
    },
    onMic(on, live) { const b = g("cmdmic"); b.classList.toggle("on", !!on); b.classList.toggle("live", !!live); b.title = micbtn.title; },
    onVoice(d) {
      const st = d.state || "idle";
      if ("wake" in d) { robot.wake = d.wake; robot.wakeReason = d.wake_reason || ""; }
      // Level-only frames (12 Hz) carry no followup flag: keep the last one while still listening.
      if (st !== "listening") robot.followup = false;
      else if ("followup" in d) robot.followup = !!d.followup;
      robot.voice = st;
      if (typeof d.level === "number") { robot.level = d.level; robot.levelAt = Date.now(); }
      renderRobot();
    },
    onConn(ok) {
      robot.conn = ok;
      if (!ok) setCmdStatus("offline", "Reconnecting…");
      else if (!robot.busy) setCmdStatus("ready", "Ready");
      renderRobot();
    },
    onModel(m) { lastModel = m; renderLimits(); },
    onError(msg) {
      setCmdStatus("error", "Error — see conversation");
      g("cmdstatus").title = String(msg || "").slice(0, 300);
      clearTimeout(errTimer);
      errTimer = setTimeout(() => { if (!robot.busy) { setCmdStatus("ready", "Ready"); g("cmdstatus").title = "Helios status"; } }, 12000);
    },
    onEvent(d) {
      if (d && d.event === "action_done") { toast(d.text || "Done", /didn't run/.test(d.text || "") ? "err" : "ok"); scheduleRefresh(300); }
    },
  };

  // ------------------------------------------------------------------ summary: nav, system, hero, metrics
  async function loadSummary() {
    try { summary = await getJSON("/dashboard/summary"); }
    catch (err) { g("sysbody").innerHTML = `<div class="empty-note">Couldn't load status (${e(err.message)})</div>`; return; }
    if (robot.voice == null && summary.voice && summary.voice.state) robot.voice = summary.voice.state;
    if (summary.voice && summary.voice.state === "listening" && robot.voice === "listening") robot.followup = !!summary.voice.followup;
    renderNav(); renderSystem(); renderHero(); renderMetrics(); renderRobot();
  }
  function renderNav() {
    const mods = Object.fromEntries((summary.modules || []).map(m => [m.id, m]));
    document.querySelectorAll(".navi").forEach(b => {
      const m = mods[b.dataset.nav], ind = b.querySelector(".ind");
      if (m) { ind.dataset.s = m.state; b.title = `${m.label}: ${m.detail}`; }
      else { ind.removeAttribute("data-s"); b.title = b.textContent.trim(); }
    });
  }
  function meter(pct, hot) { return `<div class="meter${hot ? " hot" : ""}"><i style="width:${Math.max(0, Math.min(100, pct))}%"></i></div>`; }
  function renderSystem() {
    const s = summary.system || {}, v = summary.voice || {};
    const rows = [];
    if (s.cpu != null) rows.push(`<div class="kv"><span>CPU</span><b>${Math.round(s.cpu)}%</b></div>${meter(s.cpu, s.cpu > 85)}`);
    else rows.push(`<div class="kv"><span>CPU</span><b class="na">measuring…</b></div>`);
    if (s.ram) rows.push(`<div class="kv"><span>Memory</span><b>${s.ram.used_gb} / ${s.ram.total_gb} GB</b></div>${meter(s.ram.pct, s.ram.pct > 88)}`);
    (s.disks || []).forEach(d => rows.push(`<div class="kv"><span>Disk ${e(d.drive)}</span><b class="${d.free_gb < 5 ? "bad" : ""}">${d.free_gb} GB free</b></div>`));
    if (s.battery) rows.push(`<div class="kv"><span>Battery</span><b>${s.battery.pct}%${s.battery.plugged ? " · charging" : ""}</b></div>`);
    rows.push(`<div class="kv"><span>Voice daemon</span><b class="${v.daemon ? "ok" : (v.enabled ? "bad" : "na")}">${v.daemon ? "running" : (v.enabled ? "not running" : "off")}</b></div>`);
    rows.push(`<div class="kv"><span>Helios</span><b>v${e(s.version || "?")} · ${robot.conn ? "connected" : "reconnecting"}</b></div>`);
    g("sysbody").innerHTML = rows.join("");
  }
  function renderHero() {
    const d = new Date();
    g("herodate").textContent = d.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" });
    const m = summary.metrics || {}, bits = [];
    if (m.to_approve) bits.push(`${m.to_approve} outreach draft${m.to_approve === 1 ? " is" : "s are"} waiting for your approval`);
    const proj = (summary.modules || []).find(x => x.id === "projects");
    if (proj && proj.state === "warn") bits.push(`projects: ${proj.detail}`);
    const night = (summary.modules || []).find(x => x.id === "night");
    if (night && night.state !== "off") bits.push(`Night Mode: ${night.detail}`);
    if (m.research_week) bits.push(`${m.research_week} new research finding${m.research_week === 1 ? "" : "s"} this week`);
    g("herosub").textContent = bits.length ? bits.join(" · ") + "."
      : "All quiet. Ask me anything above, or say the wake word.";
  }
  const MICONS = {
    biz: '<svg viewBox="0 0 24 24"><path d="M4 10v10h16V10M3 10l2-6h14l2 6"/><path d="M10 20v-5h4v5"/></svg>',
    qual: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M8.5 12.5l2.3 2.3 4.7-5"/></svg>',
    appr: '<svg viewBox="0 0 24 24"><path d="M12 3l7 3v6c0 4.5-3 7.6-7 9-4-1.4-7-4.5-7-9V6z"/><path d="M9 12l2 2 4-4"/></svg>',
    cont: '<svg viewBox="0 0 24 24"><path d="M22 2L11 13M22 2l-7 20-4-9-9-4z"/></svg>',
    res: '<svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/></svg>',
    tok: '<svg viewBox="0 0 24 24"><path d="M13 2L4 14h7l-1 8 9-12h-7z"/></svg>',
  };
  function renderMetrics() {
    const m = summary.metrics || {};
    const card = (ic, color, label, val, sub, tip) =>
      `<div class="metric${ic === "appr" ? " clickable" : ""}" style="--mc:${color}" title="${e(tip)}" data-m="${ic}"><div class="ml">${MICONS[ic]}${e(label)}</div>` +
      `<div class="mv">${e(val)}</div><div class="ms">${e(sub)}</div></div>`;
    g("metrics").innerHTML = [
      card("biz", "var(--neon)", "Businesses found", m.businesses ?? 0, m.businesses_week ? `+${m.businesses_week} this week` : "from OpenStreetMap",
           "Local businesses in the prospect database (rejected/archived excluded)"),
      card("qual", "var(--green)", "Qualified", m.qualified ?? 0, "clear gap + evidence", "Qualified or drafted prospects"),
      card("appr", "var(--orange)", "To approve", m.to_approve ?? 0, "click to read & send", "Open the outreach drafts — read each one, then Approve & send"),
      card("cont", "var(--purple)", "Contacted", m.contacted ?? 0, `${m.approved ?? 0} approved, not sent yet`,
           "Marked contacted only with evidence of your send"),
      card("res", "#5ee7c4", "Research · 7 days", m.research_week ?? 0, `${m.leads_week ?? 0} freelance leads`, "Findings in your research library"),
      card("tok", "var(--amber)", "AI tokens today", fmtTok(m.tokens_today || 0), "measured by Helios", "From data/usage.jsonl — not your provider quota"),
    ].join("");
  }

  // ------------------------------------------------------------------ model limits
  const NA = (why) => `<b class="na">Not exposed</b><i class="tip" title="${e(why)}">i</i>`;
  async function loadLimits(force) {
    const btn = g("limrefresh"); if (force) btn.classList.add("spin");
    try { limitsData = await getJSON("/dashboard/limits" + (force ? "?refresh=1" : "")); }
    catch (err) { g("limbody").innerHTML = `<div class="empty-note">Couldn't load (${e(err.message)})</div>`; btn.classList.remove("spin"); return; }
    renderLimits();
    // The engine check runs in the background — pick its result up a little later.
    if (limitsData.health && limitsData.health.checking) setTimeout(() => loadLimits(false), 9000);
    else btn.classList.remove("spin");
    if (force) loadSummary();
  }
  function renderLimits() {
    const L = limitsData; if (!L) return;
    const h = L.health || {}, p = L.provider || {}, loc = L.local || {}, why = p.why || "Not exposed by the current interface.";
    const chatModel = (L.models || [])[0];
    const health = h.ok === true ? `<b class="ok">reachable</b>` : h.ok === false ? `<b class="bad">unavailable</b>`
      : h.checking ? `<b class="na">checking…</b>` : `<b class="na">${e(h.detail || "not checked")}</b>`;
    const pv = (v) => v == null ? NA(why) : `<b>${e(v)}</b>`;
    const top = (loc.by_purpose || []).slice(0, 3).map(x => `${x.purpose} ${fmtTok(x.tokens)}`).join(" · ");
    g("limbody").innerHTML =
      `<div class="kv"><span>Backend</span><b title="${e(L.backend)}">${e(L.backend)}</b></div>` +
      `<div class="kv"><span>Engine</span>${health}</div>` +
      `<div class="kv"><span>Model</span><b title="Configured live-chat model">${e(chatModel ? chatModel.model : "—")}</b></div>` +
      (lastModel ? `<div class="kv"><span>Last used</span><b>${e(lastModel)}</b></div>` : "") +
      `<div class="limgroup"><div class="gl">Provider quota</div>` +
      `<div class="kv"><span>Session</span>${pv(p.session)}</div>` +
      `<div class="kv"><span>Weekly</span>${pv(p.weekly)}</div>` +
      `<div class="kv"><span>Resets</span>${pv(p.reset)}</div>` +
      `<div class="kv"><span title="Model context window">Context</span>${pv(p.context_window)}</div></div>` +
      `<div class="limgroup"><div class="gl" title="${e(loc.source || "")}">Measured by Helios</div>` +
      `<div class="kv"><span>Today</span><b>${fmtTok((loc.today || {}).in + (loc.today || {}).out || 0)} tok · ${(loc.today || {}).calls || 0} calls</b></div>` +
      `<div class="kv"><span>7 days</span><b>${fmtTok((loc.week || {}).in + (loc.week || {}).out || 0)} tok · ${(loc.week || {}).calls || 0} calls</b></div>` +
      (top ? `<div class="kv"><span>Top today</span><b title="${e(top)}">${e(top)}</b></div>` : "") + `</div>` +
      ((L.models || []).some(m => m.offered === false)
        ? `<div class="limfoot" style="color:var(--orange)">A configured model isn't offered by your account — see AI Insights.</div>` : "") +
      `<div class="limfoot">Updated ${hm(L.updated)}${h.at ? ` · engine checked ${hm(h.at)}` : ""}` +
      (h.ok === false ? `<br>${e(h.detail || "")}` : "") + `</div>` +
      renderAI(L.ai);
  }

  // AI provider section: Helios's provider engine + Antigravity availability. Every number is
  // Helios's own request log or copied from the local gateway; quotas are never estimated.
  function renderAI(A) {
    if (!A) return "";
    const gw = A.gateway || {}, ag = A.antigravity || {}, ov = A.override || {}, lt = A.last_turn;
    const on = A.engine === "providers";
    const pin = ov.model || ov.profile || "auto";
    const opt = (v, label) => `<option value="${e(v)}"${pin === v ? " selected" : ""}>${e(label)}</option>`;
    const routes = (A.stats || []).slice(0, 4).map(s =>
      `<div class="kv" title="${e((s.upstreams || []).join(", ") || "no upstream reported")}${s.last_error ? " | last error: " + e(s.last_error) : ""}">` +
      `<span>${e(s.route)}</span><b>${Math.round((s.success_rate || 0) * 100)}% of ${s.requests} · ` +
      `TTFT ${s.ttft_median_ms ?? "—"}/${s.ttft_p95_ms ?? "—"} ms` +
      (s.failovers ? ` · ${s.failovers} failover` : "") + (s.rate_limited ? ` · ${s.rate_limited}×429` : "") + `</b></div>`).join("");
    const cool = (A.providers || []).filter(p => p.cooldown_s).map(p => `${p.id} ${p.cooldown_s}s (${p.cooldown_why})`).join(", ");
    return `<div class="limgroup" id="aisec"><div class="gl">AI provider${on ? "" : " (not the active engine)"}</div>` +
      `<div class="kv"><span>Gateway</span>${gw.healthy ? `<b class="ok">answering</b>` : `<b class="${on ? "bad" : "na"}">${gw.installed ? "not running" : "not installed"}</b>`}</div>` +
      `<div class="kv"><span>Keys</span><b>${e((gw.providers_configured || []).join(", ") || "none yet")}</b></div>` +
      (lt ? `<div class="kv"><span>Last turn</span><b title="${e(lt.upstream_model || "")}">${e(lt.route)}${lt.upstream_model ? " → " + e(lt.upstream_model) : ""}` +
            `${lt.ok ? "" : " (failed)"}${lt.ttft_ms != null ? ` · ${lt.ttft_ms} ms` : ""}</b></div>` : "") +
      routes +
      (cool ? `<div class="kv"><span>Cooling</span><b style="color:var(--orange)">${e(cool)}</b></div>` : "") +
      `<div class="kv"><span>Model</span><select id="aipin" aria-label="AI model selection" ${on ? "" : "disabled"}>` +
        opt("auto", "Auto (per message)") + opt("fast", "Fast (free-fast)") + opt("general", "General (free)") + opt("smart", "Smart (free-smart)") +
        (ov.model ? opt(ov.model, ov.model) : "") + `</select></div>` +
      `<div class="kv"><span>Antigravity</span><b>${ag.installed ? (ag.enabled ? "available" : "disabled") : "not installed"}` +
        `${ag.is_engine ? " · active engine" : ""}</b></div>` +
      `<div class="kv"><span title="Answer with Antigravity only when every provider failed within ${e(ag.fallback_fast_window_s)} s">Fallback</span>` +
        `<label class="small"><input type="checkbox" id="aifallback" ${ag.fallback ? "checked" : ""} ${ag.installed ? "" : "disabled"}> to Antigravity</label></div>` +
      `<div class="kv"><span>Gateway</span><span><button class="ghost sm" id="aigwrestart">Restart</button></span></div>` +
      `<div class="limfoot" title="${e(A.quota_note || "")}">Upstream quotas: not reported · numbers above are Helios's own log</div></div>`;
  }
  g("limbody").addEventListener("change", async ev => {
    try {
      if (ev.target.id === "aipin") {
        const v = ev.target.value;
        await postJSON("/ai/action", ["auto", "fast", "general", "smart"].includes(v)
          ? { action: "override", profile: v } : { action: "override", model: v });
        toast(v === "auto" ? "AI model: automatic per message" : `AI pinned to ${v}`);
      } else if (ev.target.id === "aifallback") {
        await postJSON("/ai/action", { action: "antigravity", fallback: ev.target.checked });
        toast(ev.target.checked ? "Antigravity fallback on (fast failures only)" : "Antigravity fallback off");
      } else return;
      loadLimits(false);
    } catch (err) { toast("Couldn't change that: " + err.message, "bad"); loadLimits(false); }
  });
  g("limbody").addEventListener("click", async ev => {
    if (ev.target.id !== "aigwrestart") return;
    ev.target.disabled = true;
    try {
      const r = await postJSON("/ai/action", { action: "gateway", op: "restart" });
      toast(r.ok ? "AI gateway restarted" : "Gateway didn't start: " + (r.error || "see logs/freellm.log"), r.ok ? "" : "bad");
    } catch (err) { toast("Couldn't restart: " + err.message, "bad"); }
    loadLimits(false);
  });
  g("limrefresh").addEventListener("click", () => loadLimits(true));
  g("limsettings").addEventListener("click", () => g("setbtn").click());

  // ------------------------------------------------------------------ top leads table
  const T = { q: "", status: "active", prio: "", sortK: "", asc: false, page: 0, per: 8 };
  function filtered() {
    const q = T.q.toLowerCase();
    let rows = biz.filter(r => {
      if (T.status === "active" && ["ARCHIVED", "REJECTED"].includes(r.status)) return false;
      if (T.status === "contacted" && !CONTACTED.includes(r.status)) return false;
      if (T.status === "closed" && !["ARCHIVED", "REJECTED"].includes(r.status)) return false;
      if (T.status === "needs_pricing" && !(r.price === "NEEDS USER PRICING" &&
          ["QUALIFIED", "DRAFTED", "APPROVED"].includes(r.status))) return false;
      if (!["active", "contacted", "closed", "all", "needs_pricing"].includes(T.status) && r.status !== T.status) return false;
      if (T.prio && r.priority !== T.prio) return false;
      return !q || `${r.name} ${r.area} ${r.category}`.toLowerCase().includes(q);
    });
    if (T.sortK) {
      const k = T.sortK, dir = T.asc ? 1 : -1;
      rows = rows.slice().sort((a, b) => {
        let x = a[k], y = b[k];
        if (k === "priority") { x = x || "Z"; y = y || "Z"; return (x < y ? -1 : x > y ? 1 : 0) * -dir; }
        if (x == null) x = -1; if (y == null) y = -1;
        return (typeof x === "number" ? x - y : String(x).localeCompare(String(y))) * dir;
      });
    }
    return rows;
  }
  function scoreCell(v) { return v == null ? `<span class="score sx">—</span>` : `<span class="score s${v}">${v}/5</span>`; }
  function renderTable() {
    const rows = filtered(), pages = Math.max(1, Math.ceil(rows.length / T.per));
    T.page = Math.min(T.page, pages - 1);
    const slice = rows.slice(T.page * T.per, T.page * T.per + T.per);
    const body = g("lbody");
    if (!biz.length) {
      body.innerHTML = `<tr><td colspan="8"><div class="empty-note"><b>No businesses yet.</b><br>Turn on <code>[prospecting]</code> with your areas, or use <b>Scan area</b> below. Only real OpenStreetMap listings appear here.</div></td></tr>`;
    } else if (!rows.length) {
      body.innerHTML = `<tr><td colspan="8"><div class="empty-note">Nothing matches these filters.</div></td></tr>`;
    } else {
      body.innerHTML = slice.map(r => `<tr data-id="${r.id}" class="${r.id === selId ? "sel" : ""}">` +
        `<td><div class="bname" title="${e(r.name)}">${e(r.name)}</div><div class="bcat">${e(r.category)}</div></td>` +
        `<td class="c-area">${e(r.area)}</td>` +
        `<td class="c-web"><span class="wst" title="${e(r.website || "")}">${e(r.website_status || "—")}</span></td>` +
        `<td class="num">${scoreCell(r.website_score)}</td><td class="num">${scoreCell(r.ai_score)}</td>` +
        `<td><span class="pill p${e(r.priority)}">${e(r.priority || "—")}</span></td>` +
        `<td><span class="pill st-${e(r.status)}">${e(STATUS_LABEL[r.status] || r.status)}</span></td>` +
        `<td class="c-src">${r.source_url ? `<a class="srclink" data-url="${e(r.source_url)}" title="${e(r.source_name)}">${/openstreetmap/i.test(r.source_url) ? "OSM" : "Source"} ↗</a>` : "—"}</td></tr>`).join("");
    }
    g("lcount").textContent = biz.length ? `${rows.length} of ${biz.length} businesses` : "";
    g("lpage").textContent = rows.length ? `${T.page + 1} / ${pages}` : "";
    g("lprev").disabled = T.page <= 0; g("lnext").disabled = T.page >= pages - 1;
    document.querySelectorAll("#ltable th[data-k]").forEach(th => {
      th.classList.toggle("sorted", th.dataset.k === T.sortK); th.classList.toggle("asc", th.dataset.k === T.sortK && T.asc);
    });
    document.querySelectorAll(".qa[data-qa=quote]").forEach(b => { b.disabled = !selId; });
  }
  g("lbody").addEventListener("click", ev => {
    const a = ev.target.closest(".srclink");
    if (a) { ev.stopPropagation(); openUrl(a.dataset.url); return; }
    const tr = ev.target.closest("tr[data-id]");
    if (tr) { selectProspect(+tr.dataset.id); openRp(); }
  });
  g("lq").addEventListener("input", () => { T.q = g("lq").value.trim(); T.page = 0; renderTable(); });
  g("lstatus").addEventListener("change", () => { T.status = g("lstatus").value; T.page = 0; renderTable(); });
  g("lprio").addEventListener("change", () => { T.prio = g("lprio").value; T.page = 0; renderTable(); });
  g("lprev").addEventListener("click", () => { T.page--; renderTable(); });
  g("lnext").addEventListener("click", () => { T.page++; renderTable(); });
  document.querySelectorAll("#ltable th[data-k]").forEach(th => th.addEventListener("click", () => {
    const k = th.dataset.k;
    if (T.sortK === k) { if (T.asc) { T.sortK = ""; T.asc = false; } else T.asc = true; } else { T.sortK = k; T.asc = false; }
    renderTable();
  }));

  // ------------------------------------------------------------------ business data (table, coverage, map)
  async function loadBusiness() {
    let data;
    try { data = await getJSON("/dashboard/business"); } catch (err) {
      g("lbody").innerHTML = `<tr><td colspan="8"><div class="empty-note">Couldn't load businesses (${e(err.message)})</div></td></tr>`; return;
    }
    biz = data.items || [];
    renderTable(); renderCoverage(data.coverage || []);
    if (selId == null || !biz.some(r => r.id === selId)) {
      const f = summary && summary.featured;
      if (f != null) selectProspect(f, true); else renderProspect(null);   // never leave the panel blank
    }
    loadMap();
  }
  function renderCoverage(rows) {
    if (!rows.length) {
      g("covbody").innerHTML = `<div class="empty-note">No areas scanned yet.<br>Coverage appears here as OpenStreetMap cells are searched.</div>`; return;
    }
    g("covbody").innerHTML = rows.map(r => {
      const pct = r.cells ? Math.round(100 * r.done / r.cells) : 0;
      return `<div class="covrow"><div class="ct"><b title="${e(r.area)}">${e(r.area.split(",")[0])}</b><span>${r.done}/${r.cells} cells</span></div>` +
        meter(pct) + `<div class="cs">${r.candidates} businesses · ${r.qualified} qualified${r.failed ? ` · ${r.failed} cell(s) failed` : ""}` +
        ` · last scanned ${r.last ? ago(r.last) : "never"}</div><div class="cs" title="${e(r.categories)}">${e(r.categories)}</div></div>`;
    }).join("") + `<div class="covnote">Searched OpenStreetMap only — it doesn't list every business, so this is never "everything in the area".</div>`;
  }
  // Business discovery map — a real OpenStreetMap basemap (Leaflet) with businesses plotted as
  // pins coloured by category family and ringed by lead priority. Only businesses OSM listed in
  // the searched cells are shown, and the searched cells are drawn, so it never implies a full map.
  const CAT_GROUP = { restaurant: "food", bakery: "food", hospitality: "food",
    clinic: "health", dentist: "health", retail: "retail", salon: "retail",
    repair: "services", fitness: "services", education: "services", professional: "services", workshop: "services" };
  const GROUP = { food: { label: "Food", color: "#ff6b81" }, health: { label: "Health", color: "#b78cff" },
    retail: { label: "Retail", color: "#3ddc97" }, services: { label: "Services", color: "#4aa8ff" },
    other: { label: "Other", color: "#9aa7bd" } };
  const groupOf = c => CAT_GROUP[String(c || "").toLowerCase()] || "other";
  const PRING = { A: { r: 8, w: 2.6, o: 1 }, B: { r: 6.5, w: 1.8, o: .95 }, C: { r: 5, w: 1.2, o: .9 } };

  let lmap = null, lPins = null, lCells = null, mapRaw = null, mapFit = false;
  function initMap() {
    if (lmap) return lmap;
    if (typeof L === "undefined") { g("mapbox").innerHTML = `<div class="empty-note" style="padding-top:70px">The map library didn't load.</div>`; return null; }
    lmap = L.map("mapbox", { zoomControl: true, attributionControl: false, worldCopyJump: true,
      minZoom: 2, zoomSnap: .5 }).setView([17.43, 78.45], 11);   // default: Hyderabad (SVG markers: CSS hover/select)
    L.control.attribution({ position: "bottomright", prefix: false }).addTo(lmap);
    // OpenStreetMap's own raster tiles (reliable + free + on-brand), darkened with a CSS filter on
    // .leaflet-tile — so the basemap matches the dark UI without depending on a themed tile provider.
    const base = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",
      { maxZoom: 19, attribution: "&copy; OpenStreetMap contributors", crossOrigin: true });
    let tileErrs = 0;
    base.on("tileerror", () => { if (++tileErrs === 6) g("mapbox").classList.add("tiles-off"); });   // offline: dark canvas, pins still show
    base.addTo(lmap);
    lCells = L.layerGroup().addTo(lmap);
    lPins = L.layerGroup().addTo(lmap);
    setTimeout(() => lmap && lmap.invalidateSize(), 60);
    return lmap;
  }
  async function loadMap() {
    let m; try { m = await getJSON("/dashboard/map"); } catch { return; }
    mapRaw = m;
    g("mapattr").textContent = "Data " + (m.attribution || "");
    g("mapnote").textContent = m.note || "";
    buildLegend();
    buildCatOptions(m.points || []);
    if (!initMap()) return;
    renderMap();
  }
  function buildLegend() {
    g("maplegend").innerHTML = Object.values(GROUP).map(gr =>
      `<span class="lchip"><i style="background:${gr.color}"></i>${e(gr.label)}</span>`).join("") +
      `<span class="lchip"><i class="cellchip"></i>cell searched</span>`;
  }
  function buildCatOptions(pts) {
    const sel = g("mapcat"), cur = sel.value;
    const present = [...new Set(pts.map(p => groupOf(p.cat)))];
    const order = ["food", "health", "retail", "services", "other"].filter(k => present.includes(k));
    sel.innerHTML = `<option value="">All categories</option>` +
      order.map(k => `<option value="${k}">${e(GROUP[k].label)}</option>`).join("");
    if (order.includes(cur)) sel.value = cur;
  }
  function mapFilter() {
    const q = (g("mapsearch").value || "").trim().toLowerCase();
    const cat = g("mapcat").value;
    return (mapRaw.points || []).filter(p =>
      (!cat || groupOf(p.cat) === cat) &&
      (!q || `${p.name} ${p.category} ${p.area}`.toLowerCase().includes(q)));
  }
  function renderMap(fitTo) {
    if (!lmap) return;
    lPins.clearLayers(); lCells.clearLayers();
    (mapRaw.cells || []).forEach(c => {
      const done = c.status === "done";
      L.rectangle([[c.s, c.w], [c.n, c.e]], { className: "mcell-" + (done ? "done" : "pending"),
        color: done ? "#36c5f0" : "#6b7a99", weight: 1, opacity: done ? .7 : .45,
        fill: done, fillColor: "#36c5f0", fillOpacity: done ? .07 : 0,
        dashArray: done ? null : "5 4", interactive: false }).addTo(lCells);
    });
    const pts = mapFilter();
    const bounds = [];
    pts.forEach(p => {
      const col = GROUP[groupOf(p.cat)].color;
      const pr = PRING[p.priority] || { r: 4.5, w: 1, o: .85 };
      const sel = p.id === selId;
      const mk = L.circleMarker([p.lat, p.lon], { radius: sel ? pr.r + 2 : pr.r,
        color: sel ? "#fff" : "rgba(255,255,255,.85)", weight: sel ? 3 : pr.w,
        fillColor: col, fillOpacity: pr.o, className: "mpt" + (sel ? " sel" : "") });
      mk.bindTooltip(`<b>${e(p.name)}</b><span>${e(p.category)}${p.area ? " · " + e(p.area) : ""}</span>` +
        `<span>Priority ${e(p.priority || "?")}${p.website === "none" ? " · no website" : ""}</span>`,
        { className: "mtt", direction: "top", offset: [0, -4], opacity: 1 });
      mk.on("click", () => { selectProspect(p.id); openRp(); });
      mk.addTo(lPins);
      bounds.push([p.lat, p.lon]);
    });
    (mapRaw.cells || []).forEach(c => { bounds.push([c.s, c.w], [c.n, c.e]); });
    const has = pts.length || (mapRaw.cells || []).length;
    g("mapempty").classList.toggle("hidden", !!has);
    if (!has) g("mapempty").innerHTML = `Nothing plotted yet.<br><span class="muted small">Businesses and the cells searched appear here once prospecting runs.</span>`;
    if ((fitTo || !mapFit) && bounds.length) { lmap.fitBounds(bounds, { padding: [28, 28], maxZoom: 15 }); mapFit = true; }
  }
  let mapSearchT = 0;
  g("mapsearch").addEventListener("input", () => { clearTimeout(mapSearchT); mapSearchT = setTimeout(() => renderMap(true), 220); });
  g("mapcat").addEventListener("change", () => renderMap(true));
  g("mapfit").addEventListener("click", () => renderMap(true));
  g("mapfull").addEventListener("click", () => {
    const card = g("mapcard"); card.classList.toggle("mapfull");
    document.body.classList.toggle("has-mapfull", card.classList.contains("mapfull"));
    setTimeout(() => { if (lmap) { lmap.invalidateSize(); renderMap(true); } }, 80);
  });
  document.addEventListener("keydown", ev => {
    if (ev.key === "Escape" && g("mapcard").classList.contains("mapfull")) g("mapfull").click();
  });
  let mapRz = 0;
  window.addEventListener("resize", () => { clearTimeout(mapRz); mapRz = setTimeout(() => { if (lmap) lmap.invalidateSize(); }, 200); });

  // ------------------------------------------------------------------ research + activity + upcoming
  async function loadActivity() {
    let d; try { d = await getJSON("/dashboard/activity"); } catch { return; }
    const res = d.research || [];
    g("resbody").innerHTML = res.length ? res.map(r =>
      `<div class="fitem"><span class="fdot research"></span><div class="fmain">` +
      `<div class="ftitle">${r.source_url ? `<a data-url="${e(r.source_url)}" title="${e(r.summary)}">${e(r.title)}</a>` : e(r.title)}</div>` +
      `<div class="fmeta"><span class="tag2">${e(r.topic)}</span> · ${e(r.source_name || "")} · ${ago(r.found)}</div></div></div>`).join("")
      : `<div class="empty-note">No research findings yet.<br>Night Mode research adds sourced findings here.</div>`;
    const act = d.items || [];
    g("actbody").innerHTML = act.length ? act.map(a =>
      `<div class="fitem"><span class="fdot ${e(a.kind)}"></span><div class="fmain"><div class="ftitle">${e(a.text)}</div>` +
      `<div class="fmeta">${ago(a.at)}</div></div></div>`).join("")
      : `<div class="empty-note">Nothing recorded yet.</div>`;
  }
  g("resbody").addEventListener("click", ev => { const a = ev.target.closest("a[data-url]"); if (a) openUrl(a.dataset.url); });
  async function loadUpcoming() {
    let d; try { d = await getJSON("/dashboard/upcoming"); } catch { return; }
    const it = d.items || [];
    g("upbody").innerHTML = it.length ? it.map(u =>
      `<div class="upitem ${e(u.kind)}"><span class="uptime">${u.at ? e(when(u.at)) : "Now"}</span>` +
      `<div><div class="uptitle">${e(u.title)}</div><div class="updet">${e(u.detail || "")}</div></div></div>`).join("")
      : `<div class="empty-note">Nothing scheduled.</div>`;
  }

  // ------------------------------------------------------------------ right panel: one prospect
  let cur = null;
  async function selectProspect(id, quiet) {
    selId = id;
    document.querySelectorAll("#lbody tr").forEach(tr => tr.classList.toggle("sel", +tr.dataset.id === id));
    if (lmap && mapRaw) renderMap();   // re-highlight the selected pin (canvas markers aren't DOM nodes)
    document.querySelectorAll(".qa[data-qa=quote]").forEach(b => { b.disabled = false; });
    try { cur = await getJSON("/dashboard/prospect?id=" + encodeURIComponent(id)); }
    catch (err) { if (!quiet) toast("Couldn't load that business (" + err.message + ")", "err"); return; }
    renderProspect(cur);
  }
  function auditHtml(p) {
    const a = p.audit_view || {};
    if (!a.audited) {
      return `<div class="arow2"><span>Website</span><b>${e(p.website_status || "not checked")}</b></div>` +
        (a.note ? `<div class="safe">${e(a.note)}</div>` : "") +
        (p.website ? `<div class="arow2"><span>Listed site</span><b><a class="srclink" data-url="${e(p.website)}">${e(p.website.replace(/^https?:\/\//, "").slice(0, 32))} ↗</a></b></div>` : "") +
        (a.checked ? `<div class="safe">Checked ${ago(a.checked)}</div>` : "");
    }
    return (a.rows || []).map(r => `<div class="arow2"><span>${e(r.k)}</span><b class="${r.ok === true ? "ok" : r.ok === false ? "bad" : ""}">${e(r.v)}</b></div>`).join("") +
      `<div class="safe"><a class="srclink" data-url="${e(a.url)}">${e(String(a.url).replace(/^https?:\/\//, "").slice(0, 40))} ↗</a> · audited ${ago(a.checked)}</div>`;
  }
  function renderProspect(p) {
    const body = g("rpbody");
    if (!p) {
      body.innerHTML = biz.length
        ? `<div class="rpsec"><div class="empty-note"><b>Nothing qualified yet.</b><br>${biz.length} business${biz.length === 1 ? "" : "es"} found — none researched into an opportunity so far. Pick a row in Top leads to see its details.</div></div>`
        : `<div class="rpsec"><div class="empty-note"><b>No business opportunities yet.</b><br>When the prospecting engine finds and audits local businesses, the best one appears here with its audit, package and draft.</div></div>`;
      return;
    }
    const q = p.price || "", priced = q && q !== "NEEDS USER PRICING";
    const d = p.draft || {}, drafted = p.status === "DRAFTED", contacted = CONTACTED.includes(p.status);
    const reasons = (p.reasons || []).slice(0, 5).map(r => `<li class="${r.kind === "ai" ? "ai" : ""}" title="${e(r.detail || "")}">${e(r.factor)}</li>`).join("");
    body.innerHTML =
      `<section class="rpsec"><div class="bizname">${e(p.name)}</div>` +
      `<div class="bizmeta">${e(p.category)} · ${e(p.area)} · <span class="pill st-${e(p.status)}">${e(STATUS_LABEL[p.status] || p.status)}</span> ` +
      (p.priority ? `<span class="pill p${e(p.priority)}" title="${e(p.priority_reason || "")}">Priority ${e(p.priority)}</span>` : "") + `</div>` +
      `<div class="scorepair"><div class="scorebox"><div class="sl">Website</div><div class="sv">${p.website_score == null ? "—" : p.website_score + "/5"}</div></div>` +
      `<div class="scorebox"><div class="sl">AI opportunity</div><div class="sv">${p.ai_score}/5</div></div></div>` +
      (reasons ? `<ul class="reasons">${reasons}</ul>` : `<div class="safe">No specific gaps recorded.</div>`) +
      (p.source_url ? `<div class="safe">Source: <a class="srclink" data-url="${e(p.source_url)}">${e(p.source_name || "source")} ↗</a>${p.verification ? " · " + e(p.verification) : ""}</div>` : "") +
      `</section>` +
      `<section class="rpsec"><h4>Website audit</h4>${auditHtml(p)}</section>` +
      `<section class="rpsec" id="pkgsec"><h4>Recommended package</h4>` +
      (p.package ? `<div class="pkgname">${e(p.package)}</div>` +
        (priced ? `<div class="price">${e(q)}</div>` : `<div class="price needs">Needs your pricing — add it to [prospecting.pricing]. Helios never invents prices.</div>`) +
        (p.timeline ? `<div class="safe">Timeline: about ${e(p.timeline)}</div>` : "") +
        ((p.features || []).length ? `<div class="feats">${p.features.slice(0, 8).map(f => `<span>${e(f)}</span>`).join("")}</div>` : "") +
        `<div class="dactions2"><button data-act="proposal" class="approve" style="grid-column:1/-1;background:none;color:var(--neon);border-color:rgba(34,227,255,.45)" title="Editable proposal in your vault — nothing is sent">Prepare proposal</button></div>`
        : `<div class="safe">No package yet — it's chosen once the business is researched.</div>`) +
      `</section>` +
      `<section class="rpsec"><h4>Outreach</h4>` +
      (d.body ? `<div class="arow2"><span>${d.channel === "phone" ? "Call notes" : "Email"}</span><b title="${e(d.to_source || "")}">${e(d.to || "no public contact")}</b></div>` +
        `<div class="safe" style="margin-top:4px">${e(d.subject || "")}</div>`
        : `<div class="safe">No draft yet.</div>`) +
      `<div class="dactions2">` +
      `<button data-act="view" ${d.body ? "" : "disabled"}>View</button>` +
      `<button data-act="edit" ${d.body && drafted ? "" : "disabled"} title="${drafted ? "Edit the text before approving" : "Only drafts waiting for approval can be edited"}">Edit</button>` +
      `<button data-act="reject" ${contacted || ["REJECTED", "ARCHIVED"].includes(p.status) ? "disabled" : ""}>Reject</button>` +
      `<button data-act="archive" ${p.status === "ARCHIVED" || contacted ? "disabled" : ""}>Archive</button>` +
      (d.channel === "phone"
        ? `<button data-act="review" class="approve" ${(drafted || p.status === "APPROVED") && d.to ? "" : "disabled"} title="Call notes — you call them">Call notes</button></div>` +
          `<div class="safe">No public email for this business, so these are notes for <b>you</b> to call ${e(d.to || "")}. After the call, open the notes and click <b>I called them</b>.</div>`
        : `<button data-act="review" class="approve" ${(drafted || p.status === "APPROVED") && d.to ? "" : "disabled"} title="Read the email, then Approve & send from your Gmail">Review &amp; send</button></div>` +
          `<div class="safe">Read the email first — <b>Approve &amp; send</b> sends it from your Gmail to ${e(d.to || "the business")} and marks it contacted. Nothing goes out without that click.</div>`) +
      ((p.history || []).length ? `<div class="safe">History: ${(p.history || []).slice(-3).map(h => `${e(h.event)} ${ago(h.at)}`).join(" · ")}</div>` : "") +
      `</section>`;
  }
  g("rpbody").addEventListener("click", async ev => {
    const a = ev.target.closest(".srclink"); if (a) { openUrl(a.dataset.url); return; }
    const b = ev.target.closest("button[data-act]"); if (!b || b.disabled || !cur) return;
    const act = b.dataset.act;
    if (act === "view" || act === "edit" || act === "review") { openDraft(cur, act === "edit"); return; }
    if (act === "proposal") {
      b.disabled = true;
      try {
        const r = await postJSON("/prospects/action", { id: cur.id, action: "proposal" });
        const pr = r.proposal || {};
        infoPane("Proposal — " + cur.name,
          `<div class="help">${e({ created: "Saved", refreshed: "Updated", unchanged: "Already up to date",
            new_version: "You had edited the previous one, so this is a new version" }[pr.status] || "Saved")}: ` +
          `<code>${e(pr.path || "")}</code> — edit it in Obsidian. Nothing is sent.</div><pre>${e(pr.text || "")}</pre>`);
      } catch (err) { toast("Couldn't prepare the proposal: " + err.message, "err"); }
      b.disabled = false;
      return;
    }
    const msgs = { approve: `Approve the outreach for ${cur.name}?\n\nNothing is sent — you send it yourself afterwards.`,
                   reject: `Reject ${cur.name}? It leaves the queue.`, archive: `Archive ${cur.name}?` };
    if (!window.confirm(msgs[act])) return;
    b.disabled = true;
    try {
      await postJSON("/prospects/action", { id: cur.id, action: act });
      toast(act === "approve" ? `Approved — nothing was sent. Send it yourself when ready.` : `${cur.name}: ${act}ed`, "ok");
      await selectProspect(cur.id, true); loadBusiness(); loadSummary(); loadUpcoming();
    } catch (err) { toast(`Couldn't ${act}: ${err.message}`, "err"); b.disabled = false; }
  });
  function step(dir) {
    const rows = filtered(); if (!rows.length) return;
    let i = rows.findIndex(r => r.id === selId);
    i = i < 0 ? 0 : (i + dir + rows.length) % rows.length;
    selectProspect(rows[i].id);
  }
  g("rpprev").addEventListener("click", () => step(-1));
  g("rpnext").addEventListener("click", () => step(1));

  // ------------------------------------------------------------------ draft modal
  function openDraft(p, edit) {
    const d = p.draft || {};
    g("dm_title").textContent = d.channel === "phone" ? `Call notes — ${p.name}` : `Outreach email — ${p.name}`;
    g("dm_meta").textContent = d.channel === "phone" ? `For you to use on a call or visit · ${d.to || ""}`
      : `To ${d.to || "?"} (${d.to_source || "source unknown"}) · ${STATUS_LABEL[p.status] || p.status}`;
    g("dm_subject").value = d.subject || ""; g("dm_body").value = d.body || "";
    const claims = d.claims || [];
    g("dm_claimlist").innerHTML = claims.length ? `<ul>${claims.map(c => `<li><b>${e(c.text)}</b> ← ${e(c.evidence)}</li>`).join("")}</ul>` : `<div class="safe">No factual claims in this draft.</div>`;
    setDraftEdit(!!edit && p.status === "DRAFTED");
    g("dm_edit").classList.toggle("hidden", p.status !== "DRAFTED");
    const open = ["DRAFTED", "APPROVED"].includes(p.status);
    const isMail = d.channel !== "phone";
    g("dm_send").classList.toggle("hidden", !(open && isMail && d.to));
    g("dm_called").classList.toggle("hidden", !(open && !isMail));
    g("dm_send").disabled = true; g("dm_note").classList.add("hidden");
    g("draftmodal").classList.remove("hidden");
    if (open && isMail) {
      getJSON("/dashboard/outreach").then(o => {
        const why = !o.gmail ? "Gmail isn't connected — run <code>helios gmail login</code> first."
          : !o.signature ? "Set your sign-off first so the email doesn't end with a bare “Best regards”: <code>[prospecting] signature</code> in settings.toml (e.g. your name and business)."
          : "";
        g("dm_note").innerHTML = why || `Clicking <b>Approve &amp; send</b> sends this exact text from your Gmail to <b>${e(d.to)}</b>.`;
        g("dm_note").classList.toggle("warn", !!why); g("dm_note").classList.remove("hidden");
        g("dm_send").disabled = !!why;
      }).catch(() => { g("dm_send").disabled = false; });
    }
  }
  g("dm_send").addEventListener("click", async () => {
    if (!cur) return;
    if (!g("dm_body").readOnly) { toast("Save or cancel your edit first, then send.", "err"); return; }
    const d = cur.draft || {};
    if (!window.confirm(`Send this email now from your Gmail?\n\nTo: ${d.to}\nSubject: ${d.subject}\n\nIt goes out immediately and ${cur.name} is marked contacted.`)) return;
    const b = g("dm_send"); b.disabled = true; b.textContent = "Sending…";
    try {
      await postJSON("/prospects/action", { id: cur.id, action: "send" });
      toast(`Sent to ${d.to} — ${cur.name} marked contacted.`, "ok");
      g("draftmodal").classList.add("hidden");
      await selectProspect(cur.id, true); loadBusiness(); loadSummary(); loadUpcoming();
    } catch (err) { toast("Not sent: " + err.message, "err"); b.disabled = false; }
    b.textContent = "Approve & send";
  });
  g("dm_called").addEventListener("click", async () => {
    if (!cur) return;
    if (!window.confirm(`Confirm you called or visited ${cur.name}? It will be marked contacted.`)) return;
    try {
      await postJSON("/prospects/action", { id: cur.id, action: "called" });
      toast(`${cur.name} marked contacted.`, "ok"); g("draftmodal").classList.add("hidden");
      await selectProspect(cur.id, true); loadBusiness(); loadSummary(); loadUpcoming();
    } catch (err) { toast("Couldn't record it: " + err.message, "err"); }
  });

  // Outreach drafts for potential clients — one list, opened from the "To approve" card and the
  // Gmail drawer. Click a row to read it in full, then Approve & send (or use the call notes).
  function outreachListHtml(o) {
    const it = o.items || [];
    if (!it.length) return `<div class="empty-note">No drafts waiting. New ones appear after prospecting runs.</div>`;
    const mails = it.filter(x => x.channel !== "phone").length;
    return `<div class="help">${mails} email${mails === 1 ? "" : "s"} to read &amp; send · ${it.length - mails} call note${it.length - mails === 1 ? "" : "s"} for you to call.` +
      (!o.gmail ? " Gmail isn't connected yet." : !o.signature ? " Set your email sign-off before sending." : "") + `</div>` +
      it.map(x => `<div class="oqrow" data-pid="${x.id}"><span class="pill p${e(x.priority)}">${e(x.priority || "?")}</span>` +
        `<div class="oqm"><b>${e(x.name)}</b><span>${x.channel === "phone" ? "📞 call notes · " + e(x.to) : "✉ " + e(x.to)} · ${e(x.subject)}</span></div>` +
        `<span class="oqs">${x.status === "APPROVED" ? "approved" : x.channel === "phone" ? "call" : "read & send"} ›</span></div>`).join("");
  }
  async function openOutreach() {
    const el = infoPane("Outreach drafts — potential clients", `<div class="skel"></div><div class="skel"></div>`);
    let o; try { o = await getJSON("/dashboard/outreach"); }
    catch (err) { el.innerHTML = `<div class="infopane"><div class="empty-note">Couldn't load (${e(err.message)})</div></div>`; return; }
    el.innerHTML = `<div class="infopane">${outreachListHtml(o)}</div>`;
  }
  document.addEventListener("click", async ev => {
    const row = ev.target.closest(".oqrow"); if (!row) return;
    await selectProspect(+row.dataset.pid); if (cur) openDraft(cur, false);
  });
  g("metrics").addEventListener("click", ev => { if (ev.target.closest('[data-m="appr"]')) openOutreach(); });
  function setDraftEdit(on) {
    g("dm_subject").readOnly = !on; g("dm_body").readOnly = !on;
    g("dm_save").classList.toggle("hidden", !on); g("dm_edit").textContent = on ? "Cancel edit" : "Edit";
    // Reading: show exactly what would be sent (signature card + opt-out). Editing: the raw text.
    const d = (cur && cur.draft) || {};
    const showHtml = !on && !!d.preview_html;
    g("dm_html").classList.toggle("hidden", !showHtml);
    g("dm_body").classList.toggle("hidden", showHtml);
    if (showHtml) g("dm_html").srcdoc = `<!doctype html><html><body style="margin:0;padding:16px;background:#fff">${d.preview_html}</body></html>`;
    g("dm_body").value = on ? (d.body || "") : (d.preview || d.body || "");
    if (on) g("dm_body").focus();
  }
  g("dm_edit").addEventListener("click", () => {
    const on = g("dm_body").readOnly;
    if (!on && cur) { g("dm_subject").value = (cur.draft || {}).subject || ""; g("dm_body").value = (cur.draft || {}).body || ""; }
    setDraftEdit(on);
  });
  g("dm_close").addEventListener("click", () => g("draftmodal").classList.add("hidden"));
  g("dm_save").addEventListener("click", async () => {
    if (!cur) return;
    try {
      await postJSON("/prospects/action", { id: cur.id, action: "edit", subject: g("dm_subject").value, body: g("dm_body").value });
      toast("Draft saved", "ok"); g("draftmodal").classList.add("hidden"); selectProspect(cur.id, true);
    } catch (err) { toast("Couldn't save: " + err.message, "err"); }
  });

  // ------------------------------------------------------------------ drawers: modules, projects, report, insights
  async function openModule(id, label) {
    setNav(id);
    const el = infoPane(label, `<div class="skel"></div><div class="skel"></div>`);
    let m; try { m = await getJSON("/dashboard/module?id=" + encodeURIComponent(id)); }
    catch (err) { el.innerHTML = `<div class="infopane"><div class="empty-note">Couldn't load (${e(err.message)})</div></div>`; return; }
    const stateTxt = { ok: "Ready", warn: "Needs attention", off: "Off", err: "Problem" }[m.state] || m.state;
    let actions = "";
    if (id === "voice") actions = `<button class="primary" data-x="mic">${micbtn.classList.contains("on") ? "Turn voice off" : "Turn voice on"}</button><button class="ghost" data-x="settings">Voice settings</button>`;
    if (id === "night") actions = `<button class="primary" data-x="night">Run Night Mode now</button><button class="ghost" data-x="report">Latest report</button>`;
    el.innerHTML = `<div class="infopane"><div class="kv"><span>Status</span><b class="${m.state === "ok" ? "ok" : m.state === "off" ? "na" : "bad"}">${e(stateTxt)}</b></div>` +
      `<div class="lines">${(m.lines || []).map(l => `<div>${e(l)}</div>`).join("")}</div>` +
      (m.help ? `<div class="help">${e(m.help)}</div>` : "") + (actions ? `<div class="row">${actions}</div>` : "") + `</div>`;
    if (id === "gmail") {
      const box = document.createElement("div");
      box.innerHTML = `<h5>Outreach drafts for potential clients</h5><div class="skel"></div>`;
      el.querySelector(".infopane").appendChild(box);
      getJSON("/dashboard/outreach").then(o => { box.innerHTML = `<h5>Outreach drafts for potential clients</h5>` + outreachListHtml(o); })
        .catch(err => { box.innerHTML = `<div class="empty-note">Couldn't load drafts (${e(err.message)})</div>`; });
    }
    el.querySelectorAll("[data-x]").forEach(b => b.addEventListener("click", () => {
      const x = b.dataset.x;
      if (x === "mic") { micbtn.click(); setTimeout(() => openModule(id, label), 1200); }
      else if (x === "settings") g("setbtn").click();
      else if (x === "night") runAction("night_mode");
      else if (x === "report") openReport();
    }));
  }
  async function openProjects() {
    setNav("projects");
    const el = infoPane("Projects", `<div class="skel"></div><div class="skel"></div>`);
    let d; try { d = await getJSON("/dashboard/projects"); } catch (err) { el.innerHTML = `<div class="infopane"><div class="empty-note">Couldn't load (${e(err.message)})</div></div>`; return; }
    const it = d.items || [];
    el.innerHTML = `<div class="infopane">` + (it.length ? it.map(p =>
      `<div class="prcard"><div class="prhead"><span class="prname">${e(p.project)}</span><span class="vbadge ${e(p.verdict)}">${e(p.verdict)}</span></div>` +
      ((p.issues || []).length ? `<div class="prmore"><ul>${p.issues.map(i => `<li>${e(i)}</li>`).join("")}</ul></div>` : `<div class="safe">No issues recorded.</div>`) +
      `<div class="safe">Checked ${ago(p.at)}</div></div>`).join("")
      : `<div class="empty-note">No active projects registered. Add one with <code>helios projects add &lt;path&gt;</code>.</div>`) +
      `<div class="row"><button class="primary" id="prun">Run checks now</button></div></div>`;
    const b = el.querySelector("#prun"); if (b) b.addEventListener("click", () => runAction("project_health"));
  }
  async function openReport() {
    const el = infoPane("Night Mode report", `<div class="skel"></div>`);
    let d; try { d = await getJSON("/dashboard/report"); } catch (err) { el.innerHTML = `<div class="infopane"><div class="empty-note">Couldn't load (${e(err.message)})</div></div>`; return; }
    el.innerHTML = `<div class="infopane"><pre>${e(d.text || "No night report yet.")}</pre></div>`;
  }
  // Reports / Executive Overview: pipeline, decisions, events (severity, delivered vs reviewed),
  // report history and phone calls — all from /dashboard/exec (executive.py + calling.py records).
  const exState = { range: "today", cat: "all", from: "", to: "" };
  async function openExec() {
    setNav("reports");
    const el = infoPane("Reports & executive overview", `<div class="skel"></div><div class="skel"></div>`);
    const qs = new URLSearchParams({ range: exState.range, cat: exState.cat, from: exState.from, to: exState.to });
    let d; try { d = await getJSON("/dashboard/exec?" + qs); }
    catch (err) { el.innerHTML = `<div class="infopane"><div class="empty-note">Couldn't load (${e(err.message)})</div></div>`; return; }
    const p = d.pipeline || {}, c = d.calling || {};
    const opt = (v, cur, label) => `<option value="${v}"${v === cur ? " selected" : ""}>${label}</option>`;
    const stat = (n, l) => `<div class="exstat"><b>${e(n ?? "—")}</b><span>${e(l)}</span></div>`;
    el.innerHTML = `<div class="infopane">` +
      `<div class="exfilters"><select id="ex_range">${opt("today", exState.range, "Today")}${opt("yesterday", exState.range, "Yesterday")}` +
      `${opt("7d", exState.range, "Last 7 days")}${opt("custom", exState.range, "Custom…")}</select>` +
      (exState.range === "custom" ? `<input type="date" id="ex_from" value="${e(exState.from)}"><input type="date" id="ex_to" value="${e(exState.to)}">` : "") +
      `<select id="ex_cat">${["all", "business", "research", "projects", "night", "jobs", "system", "approvals", "failures", "calls"]
        .map(k => opt(k, exState.cat, k[0].toUpperCase() + k.slice(1))).join("")}</select></div>` +
      `<h5>Business pipeline</h5><div class="exstats">${stat(p.discovered, "discovered")}${stat(p.researched, "researched")}` +
      `${stat(p.qualified, "qualified")}${stat(p.no_website_verified, "no website (verified)")}${stat(p.redesign, "redesign")}` +
      `${stat(p.strong_ai, "strong AI")}${stat(p.drafted, "drafts to approve")}${stat(p.needs_pricing, "need pricing")}` +
      `${stat(p.contacted_in_period, "contacted (verified)")}${stat(p.replies, "replies")}${stat(p.won, "won")}</div>` +
      `<div class="safe">Leads and proposals are not revenue. Nothing is sent without your approval.</div>` +
      ((p.top || []).length ? `<h5>Best opportunities</h5>` + p.top.map(t => `<div class="kv"><span>${e(t.name)} · ${e(t.category)}</span><b>${e(t.why || "—")} · ${e(t.price || "—")}</b></div>`).join("") : "") +
      `<h5>Waiting for your decision</h5>` + ((d.decisions || []).length ? (d.decisions).map(x => `<div class="kv"><span>${e(x.what)}</span><b class="na">${e(x.how || "")}</b></div>`).join("")
        : `<div class="empty-note">Nothing is waiting for you.</div>`) +
      `<h5>Events · ${d.unacked || 0} unreviewed${d.snoozed_until ? " · snoozed until " + e(hm(d.snoozed_until)) : ""}</h5>` +
      ((d.events || []).length ? d.events.map(ev => `<div class="exev${ev.acknowledged ? " acked" : ""}"><span class="sev ${e(ev.severity)}">${e(ev.severity)}</span>` +
        `<div class="what">${e(ev.summary)}${ev.count > 1 ? ` <span class="meta">×${ev.count}</span>` : ""}<div class="meta">${e(ev.source)} · ${ago(ev.last_seen)} · ` +
        `${e(ev.state)}${Object.entries(ev.delivery || {}).map(([k, v]) => ` · ${e(k)}: ${e(v.status)}`).join("")}${ev.acknowledged ? " · reviewed" : ""}</div></div>` +
        (ev.acknowledged ? "" : `<button class="ghost" data-ack="${e(ev.id)}">Reviewed</button>`) + `</div>`).join("")
        : `<div class="empty-note">No events in this period.</div>`) +
      `<div class="row"><button class="ghost" id="ex_ackall">Mark all reviewed</button><button class="ghost" id="ex_snz">${d.snoozed_until ? "Cancel snooze" : "Snooze 2 h"}</button></div>` +
      `<h5>Reports</h5>` + ((d.reports || []).length ? d.reports.map(r => `<div class="kv exrep" data-rep="${r.id}"><span>${e(r.kind)} · ${e(when(r.created))}</span><b>${e((r.summary || "").slice(0, 80))}</b></div>`).join("")
        : `<div class="empty-note">No reports in this period.</div>`) +
      `<div class="row">${["midday", "eod", "weekly"].map(k => `<button class="ghost" data-build="${k}">${{ midday: "Midday", eod: "End of day", weekly: "Weekly" }[k]} report now</button>`).join("")}</div>` +
      `<h5>Phone briefings</h5><div class="kv"><span>Status</span><b class="${c.ready ? "ok" : "na"}">${c.ready ? "ready · " + e((c.numbers || []).join(", ")) : "not set up"}</b></div>` +
      (c.reasons || []).map(r => `<div class="safe">${e(r)}</div>`).join("") +
      ((d.calls || []).length ? d.calls.slice(0, 12).map(x => `<div class="kv"><span>#${x.id} ${e(when(x.due))} · ${e(x.reason)}</span><b class="${x.status === "completed" ? "ok" : ["failed", "refused", "no-answer", "busy"].includes(x.status) ? "bad" : ""}">${e(x.status)}` +
        `${x.status === "scheduled" ? ` <button class="ghost" data-cancel="${x.id}">Cancel</button>` : ""}</b></div>`).join("") : "") +
      `<div class="help">${e(c.two_way_note || "")}. Schedule: midday ${e((d.schedule || {}).midday_time)}, end of day ${e((d.schedule || {}).eod_time)}, ` +
      `weekly ${e((d.schedule || {}).weekly_day)} ${e((d.schedule || {}).weekly_time)}; quiet hours ${e((d.schedule || {}).quiet_hours_start)}–${e((d.schedule || {}).quiet_hours_end)}.</div></div>`;
    const re = () => openExec();
    const act = async (body, msg) => { try { await postJSON("/exec/action", body); if (msg) toast(msg, "ok"); re(); } catch (err) { toast(err.message, "err"); } };
    el.querySelector("#ex_range").addEventListener("change", ev => { exState.range = ev.target.value; re(); });
    el.querySelector("#ex_cat").addEventListener("change", ev => { exState.cat = ev.target.value; re(); });
    ["ex_from", "ex_to"].forEach(id => { const i = el.querySelector("#" + id); if (i) i.addEventListener("change", ev => { exState[id.slice(3)] = ev.target.value; if (exState.from && exState.to) re(); }); });
    el.querySelectorAll("[data-ack]").forEach(b => b.addEventListener("click", () => act({ action: "ack", ids: [b.dataset.ack] })));
    el.querySelector("#ex_ackall").addEventListener("click", () => act({ action: "ack_all" }, "All events marked reviewed"));
    el.querySelector("#ex_snz").addEventListener("click", () => act({ action: "snooze", hours: d.snoozed_until ? 0 : 2 }, d.snoozed_until ? "Snooze cancelled" : "Non-critical notifications held for 2 h"));
    el.querySelectorAll("[data-cancel]").forEach(b => b.addEventListener("click", () => { if (window.confirm("Cancel this call?")) act({ action: "cancel_call", id: +b.dataset.cancel }, "Call cancelled"); }));
    el.querySelectorAll("[data-rep]").forEach(r => r.addEventListener("click", async () => {
      try { const x = await getJSON("/dashboard/exec_report?id=" + r.dataset.rep); infoPane("Report", `<pre>${e(x.text)}</pre><div class="row"><button class="ghost" id="ex_back">Back</button></div>`).querySelector("#ex_back").addEventListener("click", re); }
      catch (err) { toast(err.message, "err"); }
    }));
    el.querySelectorAll("[data-build]").forEach(b => b.addEventListener("click", async () => {
      b.disabled = true;
      try { const x = await postJSON("/exec/action", { action: "build", kind: b.dataset.build });
        infoPane("Report (preview — not saved or sent)", `<pre>${e(x.text)}</pre><div class="row"><button class="ghost" id="ex_back">Back</button></div>`).querySelector("#ex_back").addEventListener("click", re); }
      catch (err) { toast(err.message, "err"); b.disabled = false; }
    }));
  }
  // SMS: provider + masked credentials, recipients (consent / opt-out / categories), limits, history,
  // failures, test message and on/off — everything from /dashboard/sms, nothing estimated.
  async function openSms() {
    setNav("sms");
    const el = infoPane("SMS", `<div class="skel"></div><div class="skel"></div>`);
    let d; try { d = await getJSON("/dashboard/sms"); }
    catch (err) { el.innerHTML = `<div class="infopane"><div class="empty-note">Couldn't load (${e(err.message)})</div></div>`; return; }
    const st = d.status || {}, cats = d.categories || {};
    const stateCls = s => ({ DELIVERED: "ok", FAILED: "bad", SUPPRESSED: "na", CANCELLED: "na" })[s] || "";
    el.innerHTML = `<div class="infopane">` +
      `<div class="kv"><span>Status</span><b class="${st.ready ? "ok" : "bad"}">${st.ready ? "Ready" : st.enabled ? "On, but not ready" : "Off"}</b></div>` +
      `<div class="kv"><span>Provider</span><b>${e(st.provider || "-")} · ${st.provider_ready ? "configured" : "not configured"}</b></div>` +
      Object.entries(st.credentials || {}).map(([k, v]) => `<div class="kv"><span>${e(k)}</span><b class="${v === "missing" ? "na" : ""}">${e(v)}</b></div>`).join("") +
      (st.reasons || []).map(r => `<div class="safe">${e(r)}</div>`).join("") +
      `<div class="row"><button class="${st.enabled ? "ghost" : "primary"}" id="sms_toggle">${st.enabled ? "Emergency stop (turn SMS off)" : "Turn SMS on"}</button>` +
      `<button class="ghost" id="sms_test">Send me a test SMS</button></div>` +
      `<h5>Recipients</h5>` + ((d.recipients || []).length ? d.recipients.map(r =>
        `<div class="smsr" data-rid="${r.id}"><div class="smsm"><b>${e(r.name)}</b> <span class="muted small">${e(r.phone)}</span>` +
        `<div class="muted small">${r.is_owner ? "You" : "consent: " + e(r.consent)}${r.opted_out ? " · <b class='bad'>OPTED OUT</b>" : ""}` +
        `${r.enabled ? "" : " · disabled"}${!r.is_owner && r.require_approval ? " · each message needs your approval" : ""}</div>` +
        `<div class="smscats">${Object.keys(cats).filter(k => k !== "test" && k !== "message").map(k =>
          `<label title="${e(cats[k])}"><input type="checkbox" data-cat="${k}" ${r.categories.includes(k) ? "checked" : ""} ${r.opted_out ? "disabled" : ""}> ${e(k.replace(/_/g, " "))}</label>`).join("")}</div></div>` +
        `<div class="smsb"><button class="ghost sm" data-act="${r.opted_out ? "opt_in" : "opt_out"}">${r.opted_out ? "Opt back in" : "Opt out"}</button>` +
        `<button class="ghost sm" data-act="${r.enabled ? "disable_recipient" : "enable_recipient"}">${r.enabled ? "Disable" : "Enable"}</button></div></div>`).join("")
        : `<div class="empty-note">No recipients yet. Add your number with <code>helios sms me +91…</code> and others with <code>helios sms add</code> (their consent is recorded).</div>`) +
      `<h5>Limits</h5>` + Object.entries(d.limits || {}).map(([k, v]) => `<div class="kv"><span>${e(k.replace(/_/g, " "))}</span><b>${e(String(v))}</b></div>`).join("") +
      `<h5>Delivery history</h5>` + ((d.messages || []).length ? d.messages.map(m =>
        `<div class="exev"><span class="sev ${stateCls(m.status) === "ok" ? "NORMAL" : stateCls(m.status) === "bad" ? "CRITICAL" : "LOW"}">${e(m.status)}</span>` +
        `<div class="what">${e(m.body)}<div class="meta">#${m.id} · ${e(m.recipient)} ${e(m.to_masked || "")} · ${e(m.category)} · ${ago(m.created)}` +
        `${m.detail ? " · " + e(m.detail) : ""}</div></div>` +
        (m.status === "APPROVAL_REQUIRED" ? `<button class="primary sm" data-approve="${m.id}">Approve</button>` : "") +
        (["QUEUED", "APPROVAL_REQUIRED", "RETRY_SCHEDULED"].includes(m.status) ? `<button class="ghost sm" data-cancel="${m.id}">Cancel</button>` : "") +
        `</div>`).join("") : `<div class="empty-note">No SMS sent yet.</div>`) +
      `<div class="help">Only DELIVERED means the provider confirmed it reached the phone. "Sent to provider" means accepted, not yet confirmed.</div></div>`;
    const act = async (body, msg) => { try { const r = await postJSON("/sms/action", body); if (msg) toast(typeof msg === "function" ? msg(r) : msg, "ok"); openSms(); } catch (err) { toast(err.message, "err"); } };
    el.querySelector("#sms_toggle").addEventListener("click", () => {
      if (st.enabled) { if (window.confirm("Turn SMS off now? Everything pending is cancelled.")) act({ action: "off" }, "SMS turned off"); }
      else act({ action: "on" }, "SMS turned on");
    });
    el.querySelector("#sms_test").addEventListener("click", () => {
      if (window.confirm("Send ONE real test SMS to your own number now?")) act({ action: "test" }, r => `Test SMS: ${r.status}${r.detail ? " — " + r.detail : ""}`);
    });
    el.querySelectorAll(".smsr").forEach(row => {
      const rid = +row.dataset.rid;
      row.querySelectorAll("[data-act]").forEach(b => b.addEventListener("click", () => {
        if (b.dataset.act === "opt_in" && !window.confirm("Only opt someone back in if THEY asked for it. Continue?")) return;
        act({ action: b.dataset.act, recipient: rid });
      }));
      row.querySelectorAll("[data-cat]").forEach(cb => cb.addEventListener("change", () => {
        const sel = [...row.querySelectorAll("[data-cat]")].filter(x => x.checked).map(x => x.dataset.cat);
        act({ action: "categories", recipient: rid, categories: sel });
      }));
    });
    el.querySelectorAll("[data-approve]").forEach(b => b.addEventListener("click", () => act({ action: "approve", id: +b.dataset.approve }, "Approved — it goes out shortly")));
    el.querySelectorAll("[data-cancel]").forEach(b => b.addEventListener("click", () => act({ action: "cancel", id: +b.dataset.cancel }, "Cancelled")));
  }
  async function openInsights() {
    const el = infoPane("AI insights", `<div class="skel"></div>`);
    if (!limitsData) await loadLimits(false);
    const L = limitsData || {}, loc = L.local || {}, h = L.health || {};
    el.innerHTML = `<div class="infopane">` +
      `<h5>Brain</h5><div class="kv"><span>Backend</span><b>${e(L.backend || "—")}</b></div>` +
      (L.models || []).map(m => `<div class="kv"><span>${e(m.role)}</span><b class="${m.offered === false ? "bad" : ""}"` +
        `${m.offered === false ? ` title="Not in your account's agy models list — runs using it will fail"` : ""}>${e(m.model)}` +
        `${m.offered === false ? " · not offered" : ""}</b></div>`).join("") +
      `<div class="kv"><span>Engine check</span><b class="${h.ok ? "ok" : h.ok === false ? "bad" : "na"}">${e(h.detail || "not checked")}</b></div>` +
      ((h.models || []).length ? `<h5>Models your account offers (agy models)</h5>` + h.models.map(m => `<div class="kv"><span>${e(m.id)}</span><b>${e(m.name)}</b></div>`).join("") : "") +
      `<h5>Helios usage today by purpose</h5>` +
      ((loc.by_purpose || []).length ? loc.by_purpose.map(x => `<div class="kv"><span>${e(x.purpose)}</span><b>${fmtTok(x.tokens)} tok · ${x.calls} calls</b></div>`).join("")
        : `<div class="empty-note">No AI calls recorded today.</div>`) +
      `<div class="help">These are tokens Helios measured itself (${e(loc.source || "usage log")}). Your provider's quota is separate: ${e((L.provider || {}).why || "")}</div></div>`;
  }

  // ------------------------------------------------------------------ nav + shortcuts + quick actions
  document.querySelectorAll(".navi").forEach(b => b.addEventListener("click", () => {
    const id = b.dataset.nav, label = b.querySelector("span").textContent;
    if (tiny()) closeOverlays();
    if (id === "home") { setNav("home"); showView("home"); g("home").scrollTo({ top: 0, behavior: REDUCED_MOTION ? "auto" : "smooth" }); }
    else if (id === "research") { setNav("research"); showView("home"); g("rescard").scrollIntoView({ behavior: REDUCED_MOTION ? "auto" : "smooth", block: "start" }); }
    else if (id === "leads") { setNav("leads"); g("prospectbtn").click(); }
    else if (id === "projects") openProjects();
    else if (id === "reports") openExec();
    else if (id === "sms") openSms();
    else if (id === "settings") { setNav("settings"); g("setbtn").click(); }
    else openModule(id, label);
  }));
  const scrollTo = (id) => { showView("home"); g(id).scrollIntoView({ behavior: REDUCED_MOTION ? "auto" : "smooth", block: "start" }); };
  document.querySelectorAll(".shortcuts button").forEach(b => b.addEventListener("click", () => {
    const sc = b.dataset.sc;
    if (sc === "today") { scrollTo("actcard"); if (narrow()) openRp(); g("upsec").scrollIntoView({ block: "nearest" }); }
    else if (sc === "leads") scrollTo("leadscard");
    else if (sc === "research") scrollTo("rescard");
    else if (sc === "projects") openProjects();
    else if (sc === "insights") openInsights();
  }));

  async function runAction(action) {
    const ask = action === "night_mode"
      ? "Start Night Mode now?\n\nIt researches and drafts in the background (uses AI quota) and never sends anything."
      : "Run your projects' health checks now?\n\nThey run exactly the commands in your project manifests.";
    if (!window.confirm(ask)) return;
    try { const r = await postJSON("/dashboard/run", { action }); toast(r.message + " — you'll see the result here when it finishes.", "ok"); }
    catch (err) { toast("Not started: " + err.message, "err"); }
  }
  let qaKind = "";
  function askInput(kind) {
    qaKind = kind;
    const scan = kind === "scan";
    g("qa_title").textContent = scan ? "Scan an area" : "Audit a website";
    g("qa_help").textContent = scan
      ? "Helios searches OpenStreetMap for local businesses there, checks their websites and drafts outreach for the best ones. Nothing is sent."
      : "Helios opens the site in its hidden browser and checks HTTPS, speed, phone layout, contact routes, booking, WhatsApp and SEO basics.";
    g("qa_input").placeholder = scan ? "e.g. Banjara Hills, Hyderabad" : "https://example.com";
    g("qa_input").value = "";
    g("qamodal").classList.remove("hidden"); g("qa_input").focus();
  }
  function ask(text) { input.value = text; sendMessage(); }
  g("qa_cancel").addEventListener("click", () => g("qamodal").classList.add("hidden"));
  g("qa_input").addEventListener("keydown", ev => { if (ev.key === "Enter") g("qa_run").click(); });
  g("qa_run").addEventListener("click", () => {
    let v = g("qa_input").value.trim(); if (!v) { g("qa_input").focus(); return; }
    if (qaKind === "audit") {
      if (!/^https?:\/\//i.test(v)) v = "https://" + v;
      if (!/^https?:\/\/[^\s/]+\.[^\s]+/i.test(v)) { toast("That doesn't look like a website address.", "err"); return; }
      ask(`Audit the website ${v} with the prospecting website audit and tell me what you found.`);
    } else {
      ask(`Scan ${v} for local business prospects (OpenStreetMap) and research the most promising ones.`);
    }
    g("qamodal").classList.add("hidden");
  });
  document.querySelectorAll(".qa").forEach(b => b.addEventListener("click", () => {
    const k = b.dataset.qa;
    if (k === "scan" || k === "audit") askInput(k);
    else if (k === "leads") ask("Find new freelance leads for my services.");
    else if (k === "quote") {
      if (!selId) { toast("Pick a business first (Top leads or the map).", "err"); return; }
      openRp(); const s = g("pkgsec"); if (s) { s.scrollIntoView({ block: "nearest" }); s.animate?.([{ boxShadow: "0 0 0 2px var(--neon)" }, { boxShadow: "0 0 0 0 transparent" }], 1200); }
    }
    else if (k === "reports") openExec();
    else if (k === "night") runAction("night_mode");
    else if (k === "health") runAction("project_health");
  }));

  // ------------------------------------------------------------------ refresh loop
  function scheduleRefresh(ms) {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => { loadSummary().then(loadBusiness); loadActivity(); loadUpcoming(); }, ms);
  }
  function boot() {
    showView("home"); updCount(); renderRobot();
    loadSummary().then(loadBusiness);
    loadLimits(false); loadActivity(); loadUpcoming();
    setInterval(() => { if (!document.hidden) loadSummary(); }, 60000);
    setInterval(() => { if (!document.hidden) { loadBusiness(); loadActivity(); loadUpcoming(); } }, 180000);
    setInterval(() => { if (!document.hidden) loadLimits(false); }, 300000);
  }
  boot();
})();
