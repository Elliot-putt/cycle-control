(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const safeUrl = (u) => (/^https:\/\//.test(u || "") ? u : "");
  const store = {
    get(k, d) { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } },
    set(k, v) {
      try { localStorage.setItem(k, JSON.stringify(v)); } catch {}
      if (["filter", "startAs", "agentView"].includes(k)) {
        fetch("/api/prefs", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ [k]: v }) }).catch(() => {});
      }
    },
  };

  const PHASES = [
    ["refine", "Refine"], ["plan", "Plan"], ["breakdown", "Break"], ["execute", "Build"],
    ["gates", "Gates"], ["review", "Review"], ["pr", "PR"], ["ci", "CI"], ["human", "You"],
  ];

  let state = null;
  let activity = { feed: [], question: null, unavailable: false };
  let filter = "mine";
  let startAs = "auto";
  let agentView = store.get("agentView", "open") === "open" ? "open" : "done";
  let selected = store.get("selected", "");
  let tab = "activity";
  let starting = new Set();
  let message = "";
  let wasWaiting = {};
  let openTools = new Set();
  let railJson = "";
  let headJson = "";
  let bodyJson = "";

  const api = async (path, body) => {
    const res = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(data.error || res.statusText), { data });
    return data;
  };

  let nextUpOpen = store.get("nextUpOpen", false) === true;
  let nxJson = "";
  const nxStarting = new Set();

  function setNextUpOpen(open) {
    nextUpOpen = open;
    store.set("nextUpOpen", open);
    nxJson = "";
    renderNextUp();
  }

  async function setAutoPickup(enabled) {
    try {
      const view = await api("/api/nextup/auto", { enabled });
      if (state) state.nextUp = view;
    } catch (e) {
      toast(`Auto-pickup: ${e.message}`, true);
    }
    nxJson = "";
    renderNextUp();
  }

  async function askNextUp(force) {
    try {
      const view = await api("/api/nextup/refresh", { force });
      if (state) state.nextUp = view;
      nxJson = "";
      renderNextUp();
    } catch {}
  }

  function nextUpCard(p) {
    const first = p.rank === 1;
    const busy = nxStarting.has(p.id);
    const label = busy ? "Starting…" : p.action === "assign" ? "Assign &amp; start" : "Start";
    const off = busy || !p.startable;
    const inner = `<span class="nx-marq">${esc(p.title)}</span>`;
    const title = safeUrl(p.url) ? `<a class="nx-title" href="${esc(safeUrl(p.url))}" target="_blank" rel="noopener">${inner}</a>` : `<span class="nx-title">${inner}</span>`;
    return `<div class="nx-card${first ? " first" : ""}"><div class="nx-top"><span class="nx-rank mono">${p.rank}</span><span class="id mono">${esc(p.id)}</span></div>`
      + `<div class="nx-titlewrap" data-full="${esc(p.title)}">${title}</div>`
      + `<span class="nx-why mono">${esc(p.reason)}</span>`
      + `<div class="nx-foot"><span class="nx-src mono">${esc(p.sourceLabel)}</span><button class="nx-go" data-nxstart="${esc(p.id)}"${off ? " disabled" : ""}>${label}</button></div></div>`;
  }

  function fitNextUpTitles() {
    document.querySelectorAll("#nx-list .nx-titlewrap").forEach((wrap) => {
      const box = wrap.firstElementChild;
      const overflow = Math.ceil(box.firstElementChild.offsetWidth - box.clientWidth);
      wrap.classList.toggle("long", overflow > 0);
      if (overflow > 0) {
        wrap.style.setProperty("--shift", `-${overflow}px`);
        wrap.style.setProperty("--dur", `${Math.max(6, overflow / 25 + 4)}s`);
      }
    });
  }

  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { nxJson = ""; renderNextUp(); });

  function renderNextUp() {
    const n = (state && state.nextUp) || { status: "idle", picks: [], passedOver: [], count: 0, error: "", summary: "", generatedAt: 0 };
    const key = JSON.stringify([n, nextUpOpen, [...nxStarting], Math.floor(Date.now() / 60000)]);
    if (key === nxJson) return;
    nxJson = key;
    $("nextup").classList.toggle("open", nextUpOpen);
    $("nx-tab").setAttribute("aria-expanded", String(nextUpOpen));
    $("nx-tab").setAttribute("aria-label", nextUpOpen ? "Close next up drawer" : "Open next up drawer");
    $("nx-tab-label").textContent = n.count ? `Next up · ${n.count}` : "Next up";
    const auto = n.autoPickup || { enabled: false, reserve: 2, slotsFree: 0 };
    $("nx-auto").checked = auto.enabled;
    $("nx-auto-note").textContent = `keeps ${auto.reserve} ${auto.reserve === 1 ? "slot" : "slots"} free for you`;
    const busy = n.status === "running";
    $("nx-refresh").disabled = busy;
    $("nx-refresh").textContent = busy ? "Reading…" : "Refresh";
    const note = $("nx-note");
    note.className = `nx-note mono${n.error ? " err" : busy ? " busy" : ""}`;
    note.textContent = busy ? (n.generatedAt ? "Claude is picking again…" : "Claude is reading your tickets…") : n.error ? n.error : n.generatedAt ? `Updated ${ago(n.generatedAt)}` : "Ask Claude what to pick up next.";
    note.title = n.summary || "";
    $("nx-list").innerHTML = n.picks.length ? n.picks.map(nextUpCard).join("") : (!busy && n.generatedAt && !n.error ? `<div class="none">Nothing is ready to start.</div>` : "");
    fitNextUpTitles();
    const passed = $("nx-passed");
    const groups = passedGroups(n.passedOver);
    passed.hidden = !groups.length;
    passed.innerHTML = groups.length ? `<span class="nx-pass-h">Passed over</span>` + groups.map((g) => `<div class="nx-pass"><b>${esc(g.ids.join(", "))}</b><span>${esc(g.reason)}</span></div>`).join("") : "";
  }

  const shortId = (id) => String(id).replace(/^[A-Z]+-/, "");
  function shortReason(text) {
    const t = String(text).replace(/\b[A-Z]+-(\d+)/g, "$1").replace(/\s+in Linear\b/i, "").trim();
    return t.charAt(0).toLowerCase() + t.slice(1);
  }
  function passedGroups(items) {
    const by = new Map();
    for (const x of items || []) {
      const reason = shortReason(x.reason);
      if (!by.has(reason)) by.set(reason, { reason, ids: [] });
      by.get(reason).ids.push(shortId(x.id));
    }
    return [...by.values()].slice(0, 3);
  }

  async function startNextUp(id) {
    nxStarting.add(id);
    nxJson = "";
    renderNextUp();
    try {
      state = await api("/api/nextup/start", { issueId: id, mode: startAs });
      if (state.sessions.some((x) => x.id === id)) select(id);
      else if ((state.queue || []).some((q) => q.id === id)) toast(`${id} is queued: ${state.slotsUsed}/${state.maxBuilders} builders are running.`);
    } catch (e) {
      toast(`Start ${id}: ${e.message}`, true);
    } finally {
      nxStarting.delete(id);
      railJson = "";
      nxJson = "";
      render();
    }
  }

  document.addEventListener("keydown", (e) => {
    if (e.key !== "]" || e.metaKey || e.ctrlKey || e.altKey) return;
    const el = e.target;
    if (el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName) || el.closest?.(".xterm"))) return;
    e.preventDefault();
    setNextUpOpen(!nextUpOpen);
  });

  const URL_RE = /https:\/\/[^\s<>"')\]]+/g;
  const rich = (text) => {
    const raw = String(text ?? "");
    let out = "";
    let last = 0;
    for (const m of raw.matchAll(URL_RE)) {
      const url = m[0].replace(/[.,;:!?]+$/, "");
      out += esc(raw.slice(last, m.index)) + `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(url)}</a>`;
      last = m.index + url.length;
    }
    return out + esc(raw.slice(last));
  };

  let expanded = new Set(store.get("expanded", []));
  let drafts = {};
  let checking = false;
  let confirming = "";
  let confirmTimer = null;
  let approving = new Set();
  let waking = new Set();

  const phaseIndex = (phase) => PHASES.findIndex(([key]) => key === phase);
  const session = () => (state ? state.sessions.find((s) => s.id === selected) : null);
  const outcomeOf = (s) => s.outcome || s.health;
  const dotClass = (o) => ({ working: "work", waiting: "wait", done: "done", failed: "err", ended: "err", sleeping: "done", finished: "done" })[o] || "done";

  const MERGE_LABELS = ["mergequeue", "Merge Queue: Good to Go"];
  // Approved here means "in the merge queue": Cycle's own flag, or the PR already carries the merge label.
  const unqueuedOf = (s) => ((s.comments && s.comments.prs) || []).filter((p) => p.open && !p.merged && !p.owner && !p.draft && !/\/street-infra\//.test(p.url || "") && !(p.labels || []).some((l) => MERGE_LABELS.includes(l)));
  const approvedOf = (s) => (!!s.approved || !!(s.comments && s.comments.status && (s.comments.status.labels || []).some((l) => MERGE_LABELS.includes(l)))) && unqueuedOf(s).length === 0;
  const liveOf = (s) => ((s.comments && s.comments.prs) || []).filter((p) => p.open && !p.merged && !p.owner && !p.draft && !/\/street-infra\//.test(p.url || ""));
  const waitingInQueueOf = (s) => {
    const live = liveOf(s);
    return live.length > 0 && !noQueueOf(s) && live.every((p) => p.approved && (p.labels || []).some((l) => MERGE_LABELS.includes(l)));
  };
  const partialOf = (s) => !!s.approved && unqueuedOf(s).length > 0;
  const postedOf = (s) => {
    if (!s.slackLink) return false;
    const live = liveOf(s);
    const links = s.slackLinks || {};
    if (live.length && Object.keys(links).length) return live.every((p) => links[p.url]);
    return !partialOf(s);
  };
  const noQueueOf = (s) => !!(s.comments && s.comments.noQueue);
  const readyToQueue = (s) => {
    const c = s.comments || {};
    const st = c.status;
    if (!st || !st.open || st.merged || !st.approved || st.ci !== "SUCCESS" || st.conflicting) return false;
    if ((st.labels || []).some((l) => MERGE_LABELS.includes(l)) || noQueueOf(s) || postedOf(s)) return false;
    return !c.needsYou && !c.waiting && !c.gaveUp && !factoryHolding(s);
  };
  const isMerged = (s) => !!(s.comments && s.comments.status && s.comments.status.merged);

  function strip(s) {
    const at = phaseIndex(s.phase);
    const merged = isMerged(s);
    const bars = PHASES.map((_, i) => `<i class="${merged || i < at ? "d" : i === at ? "c" : ""}"></i>`);
    return bars.join("") + `<i class="${merged ? "m" : ""}"></i>`;
  }

  const ago = (t) => {
    if (!t) return "";
    const sec = Math.max(0, Math.round(Date.now() / 1000 - t));
    return sec < 60 ? "just now" : sec < 3600 ? `${Math.round(sec / 60)}m ago` : `${Math.round(sec / 3600)}h ago`;
  };

  function pollLine(c) {
    if (!c || !c.hasPr) return "";
    if (!c.enabled) return "comment polling is off";
    if (!c.checkedAt) return "comments: not checked yet";
    const parts = [`comments checked ${ago(c.checkedAt)}`, c.lastNew ? `${c.lastNew} new` : "none new"];
    if (c.deliveredAt) parts.push(`sent to builder ${ago(c.deliveredAt)}`);
    return parts.join(" · ");
  }

  const HELD_AFTER_SECONDS = 600;
  const whenText = (t) => {
    const d = new Date(t * 1000);
    const today = new Date().toDateString() === d.toDateString();
    const hm = d.toTimeString().slice(0, 5);
    return today ? hm : `${d.toLocaleDateString(undefined, { weekday: "short" })} ${hm}`;
  };
  let awayFrom = store.get("seenAt", 0);
  const markSeen = () => store.set("seenAt", Math.floor(Date.now() / 1000));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) markSeen();
    else { awayFrom = store.get("seenAt", 0); }
  });
  window.addEventListener("pagehide", markSeen);
  setInterval(() => { if (!document.hidden) markSeen(); }, 60000);

  const STAGE_NAMES = { build: "Build", review: "Review", intent: "Intent", blast: "Blast radius", security: "Security", human: "Waiting for you", escalated: "Stopped", waiting: "Waiting on PR" };
  const homeDrafts = {};
  let homeJson = "";
  const homeTerm = { xterm: null, fit: null, ws: null };

  function homeVisible() { return !!state && !session() && $("overview").hidden; }

  function renderHome(force) {
    const f = (state && state.factory) || { enabled: false };
    const badge = $("home-badge");
    const open = f.enabled ? (f.questions || []).length : 0;
    badge.hidden = !open;
    badge.textContent = open;
    const json = JSON.stringify([f, selected]);
    if (!force && json === homeJson) return;
    homeJson = json;
    $("home-off").hidden = f.enabled;
    $("home-main").hidden = !f.enabled;
    $("home-start").hidden = !(f.enabled && !f.alive);
    $("home-status").textContent = !f.enabled ? "factory off" : f.alive ? "running" : "not running";
    if (!f.enabled) {
      $("home-off").innerHTML = `Start an issue, or select an agent to see what it needs.<br><span class="muted">The software factory is off. Set <code>FACTORY=true</code> in <code>.env</code> and restart to turn it on.</span>`;
      return;
    }
    const q = f.questions || [];
    const active = document.activeElement;
    const typing = active && active.dataset && active.dataset.qdraft;
    if (!(typing && !force)) {
      $("home-questions").innerHTML = q.length
        ? `<div class="hq-h">Waiting for you<span class="n">${q.length}</span></div>` + q.map((x) => `<div class="hq"><div class="hq-t mono">${esc(x.issue || "factory")} · ${esc(x.id)}${x.comment ? " · review comment" : ""}</div><p>${esc(x.text)}</p>${x.recommendation ? `<p class="hq-rec"><b>Recommends:</b> ${esc(x.recommendation)}</p>` : ""}<textarea rows="2" data-qdraft="${esc(x.id)}" placeholder="Your answer">${esc(homeDrafts[x.id] || "")}</textarea><div class="actions">${x.recommendation ? `<button class="ghost" data-qaccept="${esc(x.id)}">Go with its recommendation</button>` : ""}<button class="send" data-qsend="${esc(x.id)}">Send answer</button></div></div>`).join("")
        : `<div class="hq-h dim">Waiting for you</div><div class="none">Nothing. The chief of staff is handling it.</div>`;
    }
    const t = f.tickets || [];
    const row = (x) => {
      const h = x.lastHandoff;
      const names = { build: "Builder", review: "Reviewer", intent: "Intent reviewer", blast: "Tripwire", security: "Security reviewer", human: "you" };
      const line = x.stage === "escalated" ? x.reason : h && h.event === "handoff" ? `${names[h.frm] || h.frm} handed to ${names[h.to] || h.to}` : h && h.event === "ci-red" ? `CI failed during ${h.during}` : h && h.event === "head-moved" ? "branch moved, starting again" : h && h.event === "retry" ? "retried" : "";
      const rounds = x.round ? ` · round ${x.round}${x.stage === "review" || x.clean ? ` · ${x.clean}/${x.cleanNeeded} clean` : ""}` : "";
      return `<div class="hb-row ${x.stage === "escalated" ? "bad" : x.stage === "human" ? "ok" : ""}"><a data-open="${esc(x.id)}" class="mono">${esc(x.id)}</a><span class="hb-title">${esc(x.title)}</span><span class="hb-stage mono">${esc(STAGE_NAMES[x.stage] || x.stage)}${esc(rounds)}</span>${line ? `<span class="hb-line muted">${esc(line)}</span>` : ""}${x.stage === "escalated" ? `<button class="ghost" data-fretry="${esc(x.id)}">Retry from review</button>` : ""}</div>`;
    };
    $("home-board").innerHTML = `<div class="hq-h dim">In the factory<span class="n">${t.length}</span></div>` + (t.length ? t.map(row).join("") : `<div class="none">No factory tickets yet. Start one and it will show here.</div>`);
  }

  function homeTerminalSync() {
    const f = (state && state.factory) || {};
    const want = homeVisible() && f.enabled && f.alive;
    if (!want) {
      const gone = homeTerm.ws;
      homeTerm.ws = null;
      if (gone) gone.close();
      if (homeTerm.xterm) homeTerm.xterm.dispose();
      homeTerm.xterm = homeTerm.fit = null;
      return;
    }
    if (homeTerm.xterm) { homeTerm.fit && homeTerm.fit.fit(); return; }
    homeTerm.xterm = new window.Terminal({
      cursorBlink: true, fontSize: 12,
      fontFamily: '"JetBrains Mono", Menlo, monospace',
      theme: { background: "#04070c", foreground: "#d9f3ff", cursor: "#3fd4ff", selectionBackground: "#3fd4ff44" },
    });
    homeTerm.fit = new window.FitAddon.FitAddon();
    homeTerm.xterm.loadAddon(homeTerm.fit);
    homeTerm.xterm.open($("home-term"));
    const send = (msg) => homeTerm.ws && homeTerm.ws.readyState === 1 && homeTerm.ws.send(JSON.stringify(msg));
    const proto = location.protocol === "https:" ? "wss" : "ws";
    homeTerm.ws = new WebSocket(`${proto}://${location.host}/ws/chief`);
    homeTerm.ws.binaryType = "arraybuffer";
    const mine = homeTerm.ws;
    mine.onclose = () => setTimeout(() => {
      if (homeTerm.ws !== mine) return;
      if (homeTerm.xterm) homeTerm.xterm.dispose();
      homeTerm.ws = homeTerm.xterm = homeTerm.fit = null;
      homeTerminalSync();
    }, 1000);
    homeTerm.ws.onopen = () => { homeTerm.fit.fit(); send({ type: "resize", rows: homeTerm.xterm.rows, cols: homeTerm.xterm.cols }); };
    homeTerm.ws.onmessage = (e) => homeTerm.xterm.write(new Uint8Array(e.data));
    homeTerm.xterm.onData((data) => send({ type: "input", data }));
    homeTerm.xterm.attachCustomKeyEventHandler((e) => {
      if (e.key !== "Enter" || !e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) return true;
      if (e.type === "keydown") send({ type: "input", data: "\x1b[13;5u" });
      return false;
    });
    homeTerm.xterm.onResize(({ rows, cols }) => send({ type: "resize", rows, cols }));
    $("home-term").addEventListener("mousedown", () => homeTerm.xterm && homeTerm.xterm.focus());
    homeTerm.xterm.focus();
  }

  function goHome() {
    if (window.cycleOverviewOff) window.cycleOverviewOff();
    selected = null;
    store.set("selected", "");
    headJson = "";
    railJson = "";
    homeJson = "";
    closeTerminal();
    render();
  }
  window.addEventListener("resize", () => homeTerm.fit && homeTerm.fit.fit());
  $("home-btn").addEventListener("click", goHome);
  $("home-start").addEventListener("click", async () => { try { await api("/api/factory/chief/start", {}); } catch (e) { message = e.message; } });
  $("empty").addEventListener("input", (e) => { const id = e.target.dataset && e.target.dataset.qdraft; if (id) homeDrafts[id] = e.target.value; });
  $("empty").addEventListener("click", async (e) => {
    const t = e.target.closest("[data-qsend],[data-qaccept],[data-fretry]");
    if (!t) return;
    const q = ((state.factory || {}).questions || []);
    try {
      if (t.dataset.fretry) { await api(`/api/factory/${encodeURIComponent(t.dataset.fretry)}/retry`, {}); return; }
      const id = t.dataset.qsend || t.dataset.qaccept;
      const found = q.find((x) => x.id === id);
      const answer = t.dataset.qaccept ? `Go with your recommendation: ${found ? found.recommendation : ""}` : (homeDrafts[id] || "").trim();
      if (!answer) return;
      const next = await api(`/api/factory/questions/${encodeURIComponent(id)}/answer`, { answer });
      delete homeDrafts[id];
      state.factory = next;
      homeJson = "";
      renderHome(true);
    } catch (err) { message = err.message; render(); }
  });

  const needsText = (c) => (c.withChief && c.withChief === c.needsYou ? `${c.needsYou} with the chief` : c.withChief ? `${c.needsYou} need${c.needsYou === 1 ? "s" : ""} you (${c.withChief} with the chief)` : `${c.needsYou} need${c.needsYou === 1 ? "s" : ""} you`);

  function commentChip(s) {
    const c = s.comments;
    if (!c) return "";
    const heldFor = c.heldSince ? Date.now() / 1000 - c.heldSince : 0;
    const held = heldFor > HELD_AFTER_SECONDS && outcomeOf(s) === "working";
    const pickup = c.waiting && !c.needsYou
      ? held
        ? `<div class="chip dim" data-comments="${esc(s.id)}" title="The builder is mid-work; the feedback goes in when it pauses">${c.waiting} review comment${c.waiting === 1 ? "" : "s"} held ${esc(ago(c.heldSince))} · builder busy</div>`
        : c.roundsPaused
          ? `<div class="chip held" data-comments="${esc(s.id)}" title="Only bot comments are left and they keep coming back. Tell the builder to carry on, or dismiss them.">${c.waiting} bot comment${c.waiting === 1 ? "" : "s"} held after 3 review rounds · needs you</div>`
          : c.gaveUp
          ? `<div class="chip held" data-comments="${esc(s.id)}" title="It was sent the feedback several times and recorded nothing">${c.waiting} review comment${c.waiting === 1 ? "" : "s"} · builder is not acting on them</div>`
          : c.stalled
            ? `<div class="chip dim" data-comments="${esc(s.id)}" title="Sent, but nothing recorded yet. Cycle sends it again.">${c.stalled} comment${c.stalled === 1 ? "" : "s"} sent ${esc(ago(c.deliveredAt))} · no reply yet</div>`
            : outcomeOf(s) === "sleeping"
              ? `<div class="chip dim" data-comments="${esc(s.id)}">${c.waiting} review comment${c.waiting === 1 ? "" : "s"} · waiting for the builder to wake</div>`
              : `<div class="chip pickup" data-comments="${esc(s.id)}"><span class="pulse"></span>picking up ${c.waiting} review comment${c.waiting === 1 ? "" : "s"}</div>`
      : "";
    const sat = c.stuck && c.stuck.since ? ` · sat ${ago(c.stuck.since)}` : "";
    const stuckLine = c.stuck ? `<div class="chip ${c.stuck.who === "you" ? "held" : "dim"}" data-comments="${esc(s.id)}" title="${c.stuck.who === "builder" ? "Cycle is sending this to the builder" : c.stuck.who === "cycle" ? "Cycle is fixing this itself" : c.stuck.who === "you" ? "Only you can move this on" : "Nothing to do yet"}">${c.stuck.who === "you" ? "needs you: " : ""}${esc(c.stuck.reason)}${sat}</div>` : "";
    const stuck = stuckLine + (c.conflictStuck ? `<div class="chip held" data-comments="${esc(s.id)}" title="Sent several times; GitHub still reports the conflict">merge conflict not fixed by the builder · needs you</div>` : "");
    const noReview = s.selfReview && s.selfReview.status === "missing" ? `<div class="chip held" title="No self-review was recorded for this PR">no self-review</div>` : "";
    const staleBody = s.bodyCheck && s.bodyCheck.status === "stale" ? `<div class="chip held" title="The PR description has not been updated since the latest push">description out of date</div>` : "";
    const poll = (stuck) + noReview + staleBody + (pollLine(c) ? `<div class="chip dim" data-comments="${esc(s.id)}" title="Click for details">${esc(pollLine(c))}</div>` : "");
    const laneText = shownLane(s);
    const lane = (laneText ? `<div class="chip lane k-${esc(laneText.replace(/[^a-z]+/g, "-"))}" data-comments="${esc(s.id)}">${esc(laneText)}</div>` : "") + (c.blockedNote ? `<div class="chip dim" data-comments="${esc(s.id)}">${esc(c.blockedNote)}</div>` : "");
    if (!c.addressed && !c.needsYou && !c.waiting) return lane + poll;
    if (pickup) return `${lane}${pickup}<div class="chip" data-comments="${esc(s.id)}">addressed ${c.addressed} · ${c.waiting} waiting</div>${poll}`;
    const needs = c.needsYou ? ` · <b>${needsText(c)}</b>` : "";
    const waiting = c.waiting ? ` · ${c.waiting} waiting` : "";
    return `${lane}<div class="chip" data-comments="${esc(s.id)}" title="Show each comment, what was done and the reply">addressed ${c.addressed}${needs}${waiting}</div>${poll}`;
  }

  // Waiting only for Elliot to read and approve the code: nothing is broken and no question is open.
  const isReviewOnly = (s) => {
    const stage = s.comments && s.comments.stage;
    const c = s.comments || {};
    if (factoryHolding(s)) return false;
    if (!(s.prUrl || knownPrUrl(s)) || approvedOf(s) || postedOf(s) || isMerged(s)) return false;
    const o = outcomeOf(s);
    if (o === "failed" || o === "ended" || o === "finished" || o === "done") return false;
    if (c.needsYou > 0 || c.waiting > 0 || s.attention) return false;
    if (stage && stage.tone === "wait" && /^Awaiting re-review/.test(stage.headline || "")) return true;
    return !stage || stage.tone === "review" || stage.tone === "work";
  };

  // Which part of the Agents list a builder sits in: what needs Elliot, what is moving, what waits on others.
  function agentBucket(s) {
    const o = outcomeOf(s);
    const c = s.comments || {};
    if (o === "failed" || o === "ended") return "needs";
    if (chiefAskOf(s) || (factoryHolding(s) && quietOf(s))) return "needs";
    if (blockedOnYou(s)) return "needs";
    if (c.needsYou > 0 || s.attention || c.gaveUp || (c.roundsPaused && !postedOf(s)) || c.conflictStuck || (c.stuck && c.stuck.who === "you")) return "needs";
    if (escalatedOf(s) || waitingOf(s)) return "parked";
    if (isReviewOnly(s) || readyToQueue(s)) return "review";
    if (c.waiting > 0 || o === "working") return "working";
    if (factoryHolding(s) && !approvedOf(s) && !isMerged(s)) return "working";
    if (approvedOf(s) || postedOf(s) || isMerged(s) || o === "sleeping" || s.phase === "human") return "parked";
    return "working";
  }

  const stackOf = (s) => (s.comments && s.comments.stack) || [];
  function stackChip(s) {
    const st = stackOf(s);
    if (!st.length) return "";
    const merged = st.filter((p) => p.merged).length;
    const handled = st.filter((p) => p.owner);
    const owners = handled.length ? `<div class="chip dim" title="Its review comments go to the builder that opened it">review of ${handled.map((p) => `#${p.number}`).join(", ")} is with ${esc([...new Set(handled.map((p) => p.owner))].join(", "))}</div>` : "";
    return owners + `<div class="a-meta"><span class="${merged === st.length ? "stk-m" : merged ? "stk-p" : "stk-n"}">${merged} of ${st.length} PRs merged</span></div>`;
  }

  const SPARK = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"></path><path d="M19 17l.7 2 2 .7-2 .7-.7 2-.7-2-2-.7 2-.7z"></path></svg>';
  const suggestedMark = (s) => (s.origin === "suggested" ? `<span class="nx-mark" data-tip="Auto-suggested ticket">${SPARK}</span>` : "");

  const HOLD_STAGE = { headline: "Factory checks running", tone: "work" };
  const BUILD_HOLD_STAGE = { headline: "Builder addressing review comments", tone: "work" };
  const READY_HOLD_STAGE = { headline: "Waiting for the builder to hand over", tone: "work" };
  const QUIET_HOLD_STAGE = { headline: "Builder stopped: see its note", tone: "need" };
  const quietOf = (s) => {
    const f = s.factory || {};
    return f.enabled && f.stage === "build" && !f.awaitingFix && !f.queued && s.comments && s.comments.hasPr ? s.comments.quietSay || "" : "";
  };
  const stackSuffix = (f) => {
    const p = f.prs || {};
    return p.total > 1 ? ` (PR ${Math.min(p.done + 1, p.total)} of ${p.total})` : "";
  };
  const holdStage = (s) => {
    const f = s.factory || {};
    if (f.stage !== "build") return { ...HOLD_STAGE, headline: HOLD_STAGE.headline + stackSuffix(f) };
    if (f.awaitingFix) return BUILD_HOLD_STAGE;
    if (f.queued) return { headline: `Next PR waits for its CI${stackSuffix(f)}`, tone: "work" };
    return quietOf(s) ? QUIET_HOLD_STAGE : READY_HOLD_STAGE;
  };
  const chiefAskOf = (s) => (((state && state.factory) || {}).questions || []).find((q) => String(q.text || "").trim().startsWith(s.id));
  const escalatedOf = (s) => !!(s.factory && s.factory.enabled && s.factory.stage === "escalated" && s.comments && s.comments.hasPr && !isMerged(s) && !approvedOf(s));
  const waitingOf = (s) => !!(s.factory && s.factory.enabled && s.factory.stage === "waiting" && s.comments && s.comments.hasPr && !isMerged(s));
  const STOP_NAMES = { build: "Builder", review: "Review", intent: "Intent", blast: "Tripwire", security: "Security" };
  const overrideStage = (s) => {
    const ask = chiefAskOf(s);
    if (ask) return { tone: "need", headline: "Waiting for your answer in Chief", next: String(ask.text).slice(0, 260) };
    const real = s.comments && s.comments.stage;
    if (real && factoryHolding(s) && (real.tone === "need" || /^Merge conflicts/.test(real.headline))) return real;
    const f = s.factory || {};
    if (waitingOf(s)) {
      const prs = (f.waitingOn || []).map((n) => "#" + n).join(", ");
      return { tone: "wait", headline: `Waiting on ${prs} to merge`, next: `${STOP_NAMES[f.waitingRole] || "A check"} says this PR depends on ${prs}. ${String(f.reason || "").slice(0, 200)} Nothing for you to do: the factory carries on when it merges or closes.` };
    }
    if (real && /^Awaiting re-review/.test(real.headline || "") && !factoryHolding(s) && !postedOf(s) && !approvedOf(s) && !isMerged(s)) {
      const who = real.headline.replace(/^Awaiting re-review by /, "");
      return { tone: "review", headline: "Ready for your approval", next: `The comments are addressed and ${who} still has to re-review. You have not posted it to Slack or queued it, so it needs your approval: approve to add mergequeue and post it. Aviator holds the PR until ${who} approves.` };
    }
    if (escalatedOf(s)) {
      const name = STOP_NAMES[f.stoppedOn] || "Factory";
      return { tone: "wait", headline: `With the chief: ${name} decision`, next: `${String(f.reason || "").slice(0, 260)} The chief of staff settles it from your recorded decisions or asks you in Chief. The checks restart when it answers or when the builder pushes a new commit.` };
    }
    return null;
  };
  const shownStage = (s) => overrideStage(s) || (factoryHolding(s) ? holdStage(s) : s.comments && s.comments.stage);
  const shownLane = (s) => (factoryHolding(s) ? "" : (s.comments && s.comments.lane) || "");

  const slotLimits = (st) => `${st.liveBuilders}/${st.maxLiveBuilders} working and ${st.reviewBuilders}/${st.maxReviewBuilders} review builders are live`;

  const blockedReason = (s) => (idleBlocked(s) ? `went quiet asking: ${s.comments.idleReason}` : String(s.note || "").replace(/^needs you:?\s*/i, ""));
  const blockedChip = (s) => {
    if (blockedWithChief(s)) return `<div class="chip dim" title="${esc(blockedReason(s))}">with the chief: ${esc(blockedReason(s))}</div>`;
    if (blockedSettled(s)) return `<div class="chip dim" title="${esc(blockedReason(s))}">settled by the chief, builder not running: ${esc(blockedReason(s))}</div>`;
    return blockedOnYou(s) ? `<div class="chip held" title="${esc(blockedReason(s))}">${esc(blockedReason(s))}</div>` : "";
  };

  function agentCard(s) {
    const o = outcomeOf(s);
    const label = (PHASES[phaseIndex(s.phase)] || [s.phase, s.phase === "starting" ? "starting" : s.phase])[1];
    let right = "";
    const shown = shownStage(s);
    if (shown) right = `<span class="${isReviewOnly(s) ? "review" : shown.tone === "need" ? "needs" : ""}" title="${esc(shown.headline + ". " + (shown.next || ""))}">${esc(shown.headline.slice(0, 34))}</span>`;
    else if (approvedOf(s)) right = `<span>${noQueueOf(s) ? "you posted it in Slack" : "you added mergequeue"}</span>`;
    else if (postedOf(s)) right = "<span>you posted it in Slack</span>";
    else if (readyToQueue(s)) right = '<span class="needs">ready: add mergequeue</span>';
    else if (blockedOnYou(s)) right = '<span class="needs">blocked: needs you</span>';
    else if (blockedWithChief(s)) right = "<span>with the chief</span>";
    else if (blockedSettled(s)) right = "<span>settled by the chief</span>";
    else if (o === "waiting") right = '<span class="needs">needs you</span>';
    else if (o === "failed") right = "<span>failed</span>";
    else if (o === "sleeping") right = "<span>sleeping</span>";
    else if (o === "ended") right = "<span>ended</span>";
    else if (o === "finished") right = "<span>finished</span>";
    else if (o === "done") right = "<span>done</span>";
    else if (s.activity) right = `<span class="live">${esc(s.activity)}</span>`;
    return `<div class="agent ${selected === s.id ? "sel" : ""} ${o === "waiting" ? "waiting" : ""} ${agentBucket(s) === "review" ? "reviewing" : ""}" data-open="${esc(s.id)}">
      <div class="a-top"><span class="dot ${isMerged(s) ? "merged" : agentBucket(s) === "review" ? "review" : dotClass(o)}"></span><span class="id">${esc(s.id)}</span>${suggestedMark(s)}<span class="t" title="${esc(s.title)}">${esc(s.title)}</span></div>
      <div class="strip">${strip(s)}</div>
      <div class="a-meta"><b>${esc(label)}</b>${right}</div>
      ${blockedChip(s)}
      ${stackChip(s)}
      ${commentChip(s)}
      <button class="nuke" data-nuke="${esc(s.id)}" title="Tear this issue down: builder, PR, assignment, worktree">Nuke</button>
    </div>`;
  }

  function startButton(i, base) {
    const busy = starting.has(i.id);
    if (i.isQueued) return '<span class="tag">queued</span>';
    const off = i.startable === false;
    const attrs = off ? `disabled title="${esc(i.startReason)}"` : busy ? "disabled" : "";
    const baseAttr = base ? ` data-base="${esc(base)}"` : "";
    const button = `<button class="go ${off ? "off" : ""}" data-start="${esc(i.id)}"${baseAttr} ${attrs}>${busy ? "Starting…" : "Start"}</button>`;
    return off ? `<span class="tip" title="${esc(i.startReason)}">${button}</span>` : button;
  }

  function issueRow(i) {
    if (i.blockedBy.length) i = { ...i, startable: false, startReason: `Blocked by ${i.blockedBy.join(", ")}.` };
    const busy = starting.has(i.id);
    const pri = i.priority === 1 ? "ur" : i.priority === 2 ? "hi" : "";
    const resume = i.hasWorktree && i.startable !== false ? `<button class="go alt" data-resume="${esc(i.id)}" ${busy ? "disabled" : ""}>Resume</button>` : "";
    return `<div class="row">
      <i class="pri ${pri}"></i>
      <a class="id" href="${esc(safeUrl(i.url))}" target="_blank">${esc(i.id)}</a>
      <span class="t" title="${esc(i.title)}">${esc(i.title)}</span>
      ${i.blockedBy.length ? `<span class="tag" title="${esc(i.startReason)}">blocked</span>` : ""}
      ${i.inCycle ? "" : '<span class="off" title="Not in this cycle">○</span>'}
      <span class="go-group">${resume}${startButton(i)}</span>
    </div>`;
  }

  const KIND_TEXT = { done: "done", pr_open: "PR open", running: "running", queued: "queued", ready: "ready", blocked: "blocked" };

  function childRow(c, issuesById, hasSession) {
    const issue = issuesById[c.id] || { id: c.id, startable: c.startable, startReason: c.startReason };
    const tag = c.kind === "pr_open" && c.prNumber ? `PR #${c.prNumber}` : c.kind === "blocked" ? `after ${c.waitingOn.join(", ")}` : KIND_TEXT[c.kind];
    const action = c.kind === "ready" ? startButton({ ...issue, startable: c.startable, startReason: c.startReason, isQueued: false }, c.base) : "";
    // A task that has a session opens it from its end tag, whether it says running or a PR number.
    const link = hasSession ? `<a class="tag link k-${c.kind}" data-open="${esc(c.id)}" title="Open the session">${esc(tag)}</a>` : c.kind === "pr_open" && c.prUrl ? `<a class="tag link" href="${esc(safeUrl(c.prUrl))}" target="_blank">${esc(tag)}</a>` : `<span class="tag k-${c.kind}">${esc(tag)}</span>`;
    return `<div class="row child">
      <i class="pri k-${c.kind}"></i>
      <a class="id" href="${esc(safeUrl(c.url))}" target="_blank">${esc(c.id)}</a>
      <span class="t" title="${esc(c.title)}">${esc(c.title)}</span>
      ${link}
      <span class="go-group">${action}</span>
    </div>`;
  }

  function groupBlock(g, issuesById, sessionsById) {
    const open = expanded.has(g.id);
    const segments = g.children.map((c) => {
      const s = sessionsById[c.id];
      const cls = s && outcomeOf(s) === "waiting" ? "w" : { done: "d", pr_open: "p", running: "c", queued: "q", ready: "r", blocked: "" }[c.kind];
      return `<i class="${cls}" title="${esc(c.id + " · " + KIND_TEXT[c.kind])}"></i>`;
    }).join("");
    const reason = g.startReason || (g.readyCount ? "" : "No sub-issue is ready to start.");
    const readyButton = `<button class="go ${reason ? "off" : ""}" data-startready="${esc(g.id)}" ${reason ? `disabled title="${esc(reason)}"` : ""}>${starting.has(g.id) ? "Starting…" : `Start ready${g.readyCount ? " (" + g.readyCount + ")" : ""}`}</button>`;
    const startReady = reason ? `<span class="tip" title="${esc(reason)}">${readyButton}</span>` : readyButton;
    return `<div class="group ${open ? "open" : ""}">
      <div class="row g-head" data-toggle="${esc(g.id)}">
        <span class="chev">${open ? "▾" : "▸"}</span>
        <a class="id" href="${esc(safeUrl(g.url))}" target="_blank">${esc(g.id)}</a>
        <span class="t" title="${esc(g.title)}">${esc(g.title)}</span>
        <span class="g-count">${g.doneCount}/${g.children.length}</span>
        <span class="go-group">${startReady}</span>
      </div>
      <div class="strip g-strip">${segments}</div>
      ${open ? g.children.map((c) => childRow(c, issuesById, !!sessionsById[c.id])).join("") : ""}
    </div>`;
  }

  function renderRail() {
    const c = state.cycle;
    $("cycle-name").textContent = c ? `Cycle ${c.number}` : "Cycle";
    const slots = state.maxBuilders ? ` · ${state.slotsUsed}/${state.maxBuilders} builders · ${state.liveBuilders || 0}/${state.maxLiveBuilders || 0} live` : "";
    $("cycle-meta").textContent = c ? `${c.days_left}d left · ${c.done}/${c.total}${slots}` : "";
    $("burn").style.right = c && c.total ? `${100 - Math.round((c.done / c.total) * 100)}%` : "100%";
    const err = $("error");
    err.hidden = !(state.error || message);
    err.textContent = message || state.error;

    const everyAgent = [...state.sessions];
    const doneCount = everyAgent.filter((a) => a.finished).length;
    document.querySelectorAll("#agentview button").forEach((b) => {
      b.classList.toggle("on", b.dataset.agentview === agentView);
      b.textContent = `${b.dataset.agentview === "open" ? "Open" : "Done"} ${b.dataset.agentview === "open" ? everyAgent.length - doneCount : doneCount}`;
    });
    const nukes = Object.values(state.nukes || {});
    const nukedIds = new Set(nukes.map((n) => n.id));
    const agents = everyAgent.filter((a) => (agentView === "done") === !!a.finished && !nukedIds.has(a.id));
    const groups = (state.groups || []).filter((g) => filter === "team" || g.isMine);
    const inGroup = new Set((state.groups || []).flatMap((g) => [g.id, ...g.children.map((c) => c.id)]));
    const issuesById = Object.fromEntries(state.issues.map((i) => [i.id, i]));
    const sessionsById = Object.fromEntries(state.sessions.map((x) => [x.id, x]));
    const queue = state.queue || [];
    const shown = state.issues.filter((i) => i.isOpen && !i.hasSession && !i.isQueued && !inGroup.has(i.id) && !nukedIds.has(i.id) && (filter === "team" || i.isMine));
    const progress = shown.filter((i) => i.isStarted);
    const blocked = shown.filter((i) => !i.isStarted && i.blockedBy.length);
    const next = shown.filter((i) => !i.isStarted && !i.blockedBy.length);
    const section = (title, rows, html, empty) =>
      `<div class="sec">${title}<span class="n">${rows.length}</span></div>` + (rows.length ? html : `<div class="none">${empty}</div>`);
    const queueRow = (q) => `<div class="row"><i class="pri k-queued"></i><span class="id">${esc(q.id)}</span><span class="t" title="${esc(q.title)}">${esc(q.title)}</span><span class="tag" title="${esc(q.hold || "")}">${q.hold ? "held" : "#" + q.position}</span><span class="go-group"><button class="go off" data-cancelq="${esc(q.id)}" title="Remove from the queue">Cancel</button></span></div>`;
    if (agentView === "done") {
      $("list").innerHTML = section("Done", agents, agents.map(agentCard).join(""), "Nothing merged or closed yet. Done builders are forgotten after two weeks.");
      return;
    }
    const bucket = { needs: [], review: [], working: [], parked: [] };
    for (const a of agents) bucket[agentBucket(a)].push(a);
    const sub = (title, rows, cls) => rows.length ? `<div class="sub ${cls}">${title}<span class="n">${rows.length}</span></div>` : "";
    const parkedOpen = expanded.has("__parked");
    const parkedShown = parkedOpen ? bucket.parked : bucket.parked.filter((a) => a.id === selected);
    const parkedHead = bucket.parked.length
      ? `<div class="sub s-parked" data-toggle="__parked" title="Waiting on reviewers, nothing for you to do">${parkedOpen ? "▾" : "▸"} Parked<span class="n">${bucket.parked.length}</span>${parkedOpen ? "" : `<span class="ids">${bucket.parked.map((a) => esc(a.id)).join(" ")}</span>`}</div>`
      : "";
    const agentHtml = nukes.map(nukeCard).join("") +
      sub("Needs you", bucket.needs, "s-needs") + bucket.needs.map(agentCard).join("") +
      sub("Ready for review", bucket.review, "s-review") + bucket.review.map(agentCard).join("") +
      sub("Working", bucket.working, "s-work") + bucket.working.map(agentCard).join("") +
      parkedHead + parkedShown.map(agentCard).join("");
    $("list").innerHTML =
      section("Agents", [...nukes, ...agents], agentHtml, "No builders running.") +
      (queue.length ? section("Queued", queue, queue.map(queueRow).join(""), "") : "") +
      (groups.length ? section("Stacks", groups, groups.map((g) => groupBlock(g, issuesById, sessionsById)).join(""), "") : "") +
      section("In progress", progress, progress.map(issueRow).join(""), "Nothing in progress.") +
      section("Up next", next, next.map(issueRow).join(""), "Nothing queued.") +
      (blocked.length ? section("Blocked", blocked, blocked.map(issueRow).join(""), "") : "");
  }

  function renderHead() {
    const s = session();
    const overviewOn = !$("overview").hidden;
    $("empty").hidden = !!s || overviewOn;
    $("panel").hidden = !s || overviewOn;
    if (!s) return;
    const o = outcomeOf(s);
    $("m-id").textContent = s.id;
    $("m-mark").hidden = s.origin !== "suggested";
    $("m-title").textContent = s.title;
    $("m-title").title = s.title;
    const pill = $("m-pill");
    const stageNow = s.comments && s.comments.stage;
    pill.className = `pill ${isReviewOnly(s) ? "review" : stageNow && stageNow.tone === "merged" ? "merged" : stageNow ? { need: "wait", review: "review", work: "work", wait: "work", done: "done" }[stageNow.tone] : dotClass(o)}`;
    pill.textContent = isReviewOnly(s) ? "Review" : o === "sleeping" ? "Sleeping" : o === "finished" && !isMerged(s) ? "Closed" : stageNow ? { need: "Needs you", review: "Review", work: "In progress", wait: "Waiting", done: "Done", merged: "Merged" }[stageNow.tone] : { working: "Working", waiting: "Needs you", failed: "Failed", ended: "Ended", done: "Done" }[o];
    $("m-linear").href = safeUrl(s.url);
    $("m-pr").hidden = !s.prUrl;
    $("m-pr").href = safeUrl(s.prUrl);
    const at = phaseIndex(s.phase);
    const merged = isMerged(s);
    const inFactory = !!(s.factory && s.factory.enabled);
    $("m-steps").hidden = inFactory;
    $("m-steps").innerHTML = inFactory ? "" : PHASES.map(([, label], i) => `<div class="st ${merged || i < at ? "d" : i === at ? "c" : ""} ${!merged && i === at && o !== "waiting" ? "work" : ""}"><i></i><span>${label}</span></div>`).join("") + `<div class="st ${merged ? "m" : ""}"><i></i><span>Merged</span></div>`;
    renderFactory(s);
    const c = s.comments || { items: [], needsYou: 0 };
    const showComments = c.items.length || c.lane || c.hasPr;
    const cnt = c.needsYou ? `<span class="cnt">· ${needsText(c)}</span>` : "";
    const tabs = [["activity", "Activity", ""], ...(showComments ? [["comments", `Comments${c.items.length ? " · " + c.items.length : ""}`, cnt]] : []), ["terminal", "Terminal", ""]];
    $("tabs").innerHTML = tabs.map(([key, label, cnt]) => `<button data-tab="${key}" class="${tab === key ? "on" : ""}">${label}${cnt}</button>`).join("");
    const banner = $("m-banner");
    const override = overrideStage(s);
    const stage = override || (s.comments && s.comments.stage);
    if (stage) {
      const st = s.comments.status || {};
      const facts = !s.comments.hasPr ? "No PR yet" : [
        st.approved ? `approved by ${(st.approvers || []).map((a) => "@" + a).join(", ")}` : "not approved",
        `${st.unresolved || 0} open thread${st.unresolved === 1 ? "" : "s"}`,
        `CI ${String(st.ci || "unknown").toLowerCase()}`,
        (st.labels || []).length ? `labels: ${st.labels.join(", ")}` : "no labels",
      ].join(" · ");
      const pulse = stage.tone === "work" || stage.tone === "need" ? '<span class="pulse"></span>' : "";
      const button = tab !== "comments" && s.comments.items.length ? `<button class="ghost" data-comments="${esc(s.id)}">Open comments</button>` : "";
      const holding = !override && factoryHolding(s);
      banner.className = `banner stage ${holding ? "factory" : stage.tone}`;
      const lead = holding ? `<i class="spin"></i><b>${esc(holdStage(s).headline)}</b><span class="muted">${esc(factoryProgress(s))}</span>` : `${pulse}<b>${esc(stage.headline)}</b><span class="muted">${esc(stage.next)}</span>`;
      banner.innerHTML = `<div class="stage-main">${lead}${button}</div><div class="stage-facts">${esc(facts)}</div>`;
      banner.hidden = false;
    } else if (blockedOnYou(s)) {
      banner.className = "banner stage need";
      banner.innerHTML = `<div class="stage-main"><span class="pulse"></span><b>Blocked: needs you</b><span class="muted">${esc(blockedReason(s))}</span></div><div class="stage-facts">No PR of its own · the builder stopped here and is waiting for a decision</div>`;
      banner.hidden = false;
    } else {
      banner.hidden = true;
    }
    $("composer").hidden = tab === "terminal" || o === "finished";
  }

  const FACTORY_ROLES = [["build", "Build"], ["ci", "CI"], ["review", "Review"], ["intent", "Intent"], ["blast", "Blast"], ["security", "Security"], ["human", "You"]];
  const STAGE_LABEL = { build: "The builder is fixing the reviewer's findings", review: "The reviewer is checking it", intent: "The intent reviewer is checking it", blast: "Tripwire is checking blast radius", security: "The security reviewer is checking it" };
  const factoryProgress = (s) => {
    const f = s.factory || {};
    if (f.stage === "build" && !f.awaitingFix) return quietOf(s) ? `Its last message: ${quietOf(s)} ` : "The builder has not marked the PR ready for the factory's checks yet. ";
    const done = f.round ? `Review round ${f.round} done${f.clean ? `, ${f.clean}/${f.cleanNeeded} clean` : ""}. ` : "";
    return `${STAGE_LABEL[f.stage] || "The factory is checking it"}. ${done}`;
  };
  const idleBlocked = (s) => !!(s.comments && !s.comments.hasPr && s.comments.idleReason);
  const blockedBase = (s) => idleBlocked(s) || (s.phase === "human" && !(s.comments && s.comments.hasPr) && /^needs you/i.test(s.note || ""));
  const blockedRouteOf = (s) => (s.comments && s.comments.blockedRoute) || "";
  const blockedOnYou = (s) => blockedBase(s) && !["chief", "settled"].includes(blockedRouteOf(s));
  const blockedWithChief = (s) => blockedBase(s) && blockedRouteOf(s) === "chief";
  const blockedSettled = (s) => blockedBase(s) && blockedRouteOf(s) === "settled";
  const factoryHolding = (s) => !!(s.factory && s.factory.enabled && !["human", "escalated", "waiting"].includes(s.factory.stage) && s.comments && s.comments.hasPr);
  function factoryHandoff(f) {
    const last = [...(f.history || [])].reverse().find((e) => ["handoff", "ci-red", "escalated", "head-moved"].includes(e.event));
    if (!last) return "";
    const name = { build: "Builder", review: "Reviewer", intent: "Intent reviewer", blast: "Tripwire", security: "Security reviewer", human: "you" };
    if (last.event === "ci-red") return `CI failed during ${last.during || "review"}, handed back to the Builder`;
    if (last.event === "head-moved") return `The branch moved during ${last.during}, starting again from review`;
    if (last.event === "escalated") return `Stopped: ${last.reason || f.reason}`;
    return `${name[last.frm] || last.frm} handed to ${name[last.to] || last.to}${last.round ? ` · round ${last.round}` : ""}`;
  }
  function renderFactory(s) {
    const box = $("m-factory");
    const f = s.factory;
    if (!f || !f.enabled) { box.hidden = true; box.innerHTML = ""; return; }
    const order = { build: 0, review: 2, intent: 3, blast: 4, security: 5, human: 6, escalated: 2, waiting: 4 };
    const at = order[f.stage] ?? 0;
    const live = { build: s.phase === "ci" ? 1 : 0 }[f.stage] ?? at;
    const sentBack = f.stage === "build" && f.awaitingFix;
    const rounds = f.round ? (f.round > f.maxRounds ? `round ${f.round} (the cap of ${f.maxRounds} counts review findings only)` : `round ${f.round} of ${f.maxRounds}`) : "";
    const label = (key, text) => {
      if (key === "build" && sentBack) return `↩ Build · fixing review r${f.round}`;
      if (key === "review" && f.round) return `${text} r${f.round}${sentBack ? " ✗" : ""}${f.stage === "review" || f.clean ? ` · ${f.clean}/${f.cleanNeeded} clean` : ""}`;
      return text;
    };
    const cells = FACTORY_ROLES.map(([key, text], i) => {
      let cls = i < live ? "d" : i === live ? (f.stage === "escalated" ? "bad" : "c") : "";
      if (key === "review" && sentBack) cls = "back";
      return `<div class="fs ${cls}"><i></i><span>${esc(label(key, text))}</span></div>`;
    }).join("");
    const line = factoryHandoff(f);
    const counter = [rounds, f.round ? `${f.clean}/${f.cleanNeeded} clean in a row` : ""].filter(Boolean).join(" · ");
    box.hidden = false;
    box.innerHTML = `<div class="fstrip">${cells}</div>${sentBack ? `<div class="fback mono">↩ Sent back to the Builder: the Reviewer asked for changes in round ${f.round}</div>` : ""}<div class="fline mono">${[line, counter].filter(Boolean).map(esc).join(" · ")}</div>`;
  }

  function activityHtml(s) {
    if (activity.unavailable) {
      return `<div class="notice">The activity feed needs the updated server. Restart Cycle Control to load it. The Terminal tab still works.</div>`;
    }
    const parts = [];
    const q = activity.question;
    const feed = q && q.kind === "text" ? activity.feed.slice(0, activity.feed.map((e) => e.kind).lastIndexOf("say")) .concat(activity.feed.slice(activity.feed.map((e) => e.kind).lastIndexOf("say") + 1)) : activity.feed;
    for (const e of feed) {
      if (e.kind === "say") {
        parts.push(`<div class="say"><span class="when">${esc(e.at)}</span><div class="md">${window.renderMarkdown(e.text)}</div></div>`);
      } else {
        const key = e.summary + (e.calls[0] ? e.calls[0].name + e.calls[0].target : "");
        const calls = e.calls.map((c) => `<div class="tool ${c.ok ? "" : "err"}">${esc(c.name)}${c.target ? " · " + esc(c.target) : ""} ${c.result ? `<span class="${c.ok ? "ok" : "bad"}">${esc(c.result)}</span>` : ""}</div>`).join("");
        parts.push(`<details class="tools ${e.failed ? "hasfail" : ""}" data-key="${esc(key)}" ${openTools.has(key) ? "open" : ""}><summary>${esc(e.summary)}</summary>${calls}</details>`);
      }
    }
    const waiting = outcomeOf(s) === "waiting";
    if (["sleeping", "ended", "failed"].includes(outcomeOf(s)) || (outcomeOf(s) === "finished" && !isMerged(s))) {
      const busy = waking.has(s.id);
      const o = outcomeOf(s);
      const finished = o === "finished";
      const title = { sleeping: "Sleeping", ended: "Ended", failed: "Crashed", finished: "Closed without merging" }[o];
      const why = finished ? "Its PR was closed without merging, so the builder was ended and will not restart on launch. It leaves the panel two weeks after closing." : o === "sleeping" ? "It was only waiting, so its process was ended to free memory. Its conversation is saved." : o === "ended" ? "Its process quit (Ctrl-C twice does that). Its conversation is saved." : "Its process crashed. Its conversation is saved.";
      const how = finished ? "Wake it only if you still need it." : "Sending a message wakes it with that message; new review feedback wakes it on its own.";
      parts.push(`<div class="ask"><b>${title}</b><div class="md"><p>${why} ${how}</p></div><div class="actions"><button class="send" data-wake="${esc(s.id)}" ${busy ? "disabled" : ""}>${busy ? "Waking…" : "Wake"}</button><button class="ghost danger" title="Start it now even though every builder slot is taken. It uses extra memory until another builder finishes." data-wake="${esc(s.id)}" data-force="1" ${busy ? "disabled" : ""}>Force wake: ignore the slot limit</button></div></div>`);
    }
    if (s.comments && s.comments.needsYou) {
      parts.push(`<div class="ask"><b>Review comments</b><div class="md"><p>${s.comments.needsYou} comment${s.comments.needsYou === 1 ? "" : "s"}: ${s.comments.withChief === s.comments.needsYou ? "with the chief, which tries first" : `${s.comments.needsYou - s.comments.withChief} awaiting your decision${s.comments.withChief ? `, ${s.comments.withChief} with the chief` : ""}`}. The builder drafted a reply for each.</p></div><div class="actions"><button class="send" data-comments="${esc(s.id)}">Open comments</button></div></div>`);
    }
    if (s.attention) {
      parts.push(`<div class="ask"><b>Rebase conflict</b><div class="md"><p>${esc(s.attention)}</p><p>The builder has not been told. Resolve it yourself in <code>${esc(s.worktree)}</code>, then press the button.</p></div><div class="actions"><button class="send" data-resolved="${esc(s.id)}">I resolved it</button></div></div>`);
    } else if (s.prUrl || knownPrUrl(s)) {
      const prUrl = s.prUrl || knownPrUrl(s);
      const busy = approving.has(s.id);
      const plan = planOf(s);
      if (plan.mode !== "wait") {
      const slackLine = s.slackLink ? ` <a href="${esc(safeUrl(s.slackLink))}" target="_blank" rel="noopener">Slack message</a>.` : "";
      const button = plan.button ? `<div class="actions"><button class="ghost" data-changes="${esc(s.id)}">Request changes</button><button class="send" data-approve="${esc(s.id)}" ${busy ? "disabled" : ""}>${busy ? plan.busy : confirming === s.id ? "Confirm: " + (factoryHolding(s) ? "approve early" : plan.button) : factoryHolding(s) ? "Approve early" : plan.button}</button></div>` : "";
      const holdLine = factoryHolding(s) ? `<p class="okline">${esc(factoryProgress(s))} You can approve early, or wait for it to hand over to you.</p>` : "";
      const done = `<p class="okline">${plan.note}${slackLine}</p>${holdLine}${button}`;
      parts.push(`<div class="ask pr ${plan.mode === "done" ? "approved" : factoryHolding(s) ? "pending" : ""}"><b>${factoryHolding(s) && plan.mode !== "done" ? `<i class="spin"></i>PR open · in the factory&#39;s pre-release checks` : plan.title}</b>${[...new Set([...String(prUrl).split(/\s+/).filter(Boolean), ...stackOf(s).filter((p) => p.open && !p.merged && !p.owner).map((p) => p.url)])].map((u) => `<p>${rich(u)}</p>`).join("")}${done}</div>`);
      }
    } else if (q || waiting) {
      const raw = q ? q.text : s.latest || "The agent is idle and waiting for your input.";
      const text = q && q.kind === "text" && q.options.length ? raw.split("\n").filter((l) => !/^\s*\d+[.)]\s/.test(l)).join("\n").trim() : raw;
      const opts = (q ? q.options : []).map((o) => `<button class="opt" data-opt="${esc(o.key)}" data-kind="${esc(q.kind)}"><kbd>${esc(o.key)}</kbd>${esc(o.label)}</button>`).join("");
      parts.push(`<div class="ask"><b>${q && q.kind === "plan" ? "Plan approval" : "Waiting on you"}</b><div class="md">${window.renderMarkdown(text)}</div>${opts ? `<div class="opts">${opts}</div>` : ""}</div>`);
    }
    const stack = stackOf(s);
    if (stack.length) {
      const rows = stack.map((p) => `<p class="sp ${p.merged ? "m" : p.open ? "o" : ""}"><i></i>${p.merged ? "Merged" : p.open ? "Still open" : "Closed"} · <a href="${esc(safeUrl(p.url))}" target="_blank" rel="noopener">#${p.number}</a></p>`).join("");
      parts.push(`<div class="ask pr"><b>${stack.filter((p) => p.merged).length} of ${stack.length} PRs merged</b>${rows}<p class="okline">This ticket is done when every PR in the stack is merged.</p></div>`);
    }
    if (isMerged(s)) {
      const at = s.comments.status.mergedAt;
      const when = at ? new Date(at).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "";
      parts.push(`<div class="ask pr merged"><b>Merged${when ? " · " + esc(when) : ""}</b><p>${rich(s.prUrl)}</p><p class="okline">The PR is on develop. Nothing more to do here.</p></div>`);
    }
    if (!parts.length) parts.push(`<div class="notice">Nothing from the agent yet.</div>`);
    return `<div class="tl">${parts.join("")}</div>`;
  }

  const STATE_TEXT = { fixed: "fixed", replied: "replied", skipped: "skipped", needs_you: "awaiting your decision", posted: "reply posted", answered: "answered to the builder", dismissed: "dismissed", queued: "queued for the builder", delivered: "with the builder" };
  const BUILDER_KINDS = { ci: "CI failing", conflict: "Merge conflict" };

  function builderCard(it, s) {
    const prUrl = safeUrl(it.url);
    const links = [
      prUrl ? `<a class="gh" href="${esc(prUrl)}" target="_blank" rel="noopener">PR ↗</a>` : "",
      prUrl && it.kind === "ci" ? `<a class="gh" href="${esc(prUrl)}/checks" target="_blank" rel="noopener">Checks ↗</a>` : "",
    ].join("");
    const head = `<div class="c-head"><b>${esc(BUILDER_KINDS[it.kind])}</b><span class="mono muted">${esc(String(it.body).split("\n")[0].slice(0, 90))}</span>${links}<span class="tag k-needs_you">needs you</span></div>`;
    const says = it.reply ? `<b>Builder says</b><div class="says md">${window.renderMarkdown(it.reply)}</div>` : `<b>Builder says</b><div class="says muted">The builder left no note.</div>`;
    const raised = `<details class="c-body"><summary>What was raised</summary><div class="md">${window.renderMarkdown(it.body)}</div></details>`;
    const opts = (it.options || []).map((o) => `<button class="opt" data-gowith="${esc(it.key)}" data-n="${esc(o.key)}" data-label="${esc(o.label)}" title="${esc(o.label)}"><kbd>${esc(o.key)}</kbd>Go with ${esc(o.key)}</button>`).join("");
    const draft = drafts[it.key] ?? "";
    return `<div class="ask c-card builder-ask">${head}${says}${raised}${opts ? `<div class="opts">${opts}</div>` : ""}<b>Tell the builder what to do</b><textarea class="draft" data-draft="${esc(it.key)}" rows="3" placeholder="e.g. Go with 2, and rerun the browser suite first">${esc(draft)}</textarea><div class="actions"><button class="send" data-answer="${esc(it.key)}">Send to builder</button><button class="ghost" data-terminal="${esc(s.id)}">Open terminal</button><button class="ghost" data-dismiss="${esc(it.key)}" title="Ignore this failing commit; a new one raises it again">Dismiss</button></div></div>`;
  }

  const linkShas = (text, repoUrl) =>
    repoUrl ? String(text).replace(/\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b/g, (sha) => `[${sha}](${repoUrl}/commit/${sha})`) : String(text);

  function commentsHtml(s) {
    const c = s.comments || { items: [], addressed: 0, needsYou: 0, waiting: 0 };
    const explain = c.hasPr ? `<div class="c-poll"><span>${esc(pollLine(c))}</span><span class="muted">Polls GitHub every ${Math.round((c.intervalSeconds || 300) / 60)} min for review comments on PR #${c.prNumber}. New ones go to the builder when it is idle.</span><button class="ghost" data-checknow="1">${checking ? "Checking…" : "Check now"}</button></div>` : "";
    const st = c.status;
    const approval = st ? `<span class="${st.approved ? "ok" : "amber"}">${st.approved ? "approved by " + st.approvers.join(", ") : st.blocking.length ? "changes requested by " + st.blocking.join(", ") : "not approved"}</span> · CI ${esc((st.ci || "unknown").toLowerCase())} · ${st.unresolved} unresolved` : "";
    const blocked = c.blockedNote ? `<div class="c-sum amber">${esc(c.blockedNote)}</div>` : "";
    const requeue = c.requeue ? `<div class="c-sum">${c.requeue.status === "requeued" ? "Re-queued" : "Not re-queued"}${c.requeue.reasons && c.requeue.reasons.length ? ": " + esc(c.requeue.reasons.join("; ")) : ""}</div>` : "";
    const head = explain + ((approval || c.lane) ? `<div class="c-sum">${c.lane ? `<b class="ok">${esc(c.lane)}</b> · ` : ""}${approval}</div>${blocked}${requeue}` : "");
    if (!c.items.length) return `<div class="tl">${head}<div class="notice">No review comments yet.</div></div>`;
    const rows = c.items.map((it) => {
      const place = it.path ? `${esc(it.path)}${it.line ? ":" + it.line : ""}` : "";
      const where = place ? ` · ${it.url ? `<a href="${esc(safeUrl(it.url))}" target="_blank" rel="noopener">${place}</a>` : place}` : "";
      const link = it.url ? `<a class="gh" href="${esc(safeUrl(it.url))}" target="_blank" rel="noopener">GitHub ↗</a>` : "";
      const base = it.state === "posted" && it.resolved ? "reply posted · resolved" : STATE_TEXT[it.state] || it.state;
      const label = it.state === "needs_you" && it.routing === "chief" ? "with the chief" : it.githubResolved && it.state !== "needs_you" ? `${base} · resolved on GitHub` : base;
      const head = `<div class="c-head"><b>@${esc(it.author)}</b><span class="mono muted">${esc(it.kind)}${where}</span>${link}<span class="tag k-${esc(it.state)}">${esc(label)}</span></div>`;
      const body = `<details class="c-body"><summary>${esc(String(it.body).split("\n")[0].slice(0, 110))}</summary><div class="md">${window.renderMarkdown(it.body)}</div></details>`;
      if (it.state === "needs_you" && BUILDER_KINDS[it.kind]) return builderCard(it, s);
      if (it.state === "needs_you") {
        const draft = drafts[it.key] ?? it.reply ?? "";
        return `<div class="ask c-card">${head}${body}<b>Drafted reply</b><textarea class="draft" data-draft="${esc(it.key)}" rows="4">${esc(draft)}</textarea><div class="actions"><button class="send" data-postreply="${esc(it.key)}" data-resolve="1" title="Post the reply and resolve the thread">Post &amp; resolve</button><button class="ghost" data-postreply="${esc(it.key)}" title="Post the reply and leave the thread open">Post reply</button><button class="ghost" data-dismiss="${esc(it.key)}">Dismiss</button></div></div>`;
      }
      const yours = it.postedUrl ? `<a class="gh" href="${esc(safeUrl(it.postedUrl))}" target="_blank" rel="noopener">Your reply ↗</a>` : "";
      const reply = it.reply ? `<div class="c-reply"><span class="muted">Reply ${yours}</span><div class="md">${window.renderMarkdown(linkShas(it.reply, c.repoUrl))}</div></div>` : "";
      return `<div class="c-card">${head}${body}${reply}</div>`;
    }).join("");
    const needs = c.needsYou ? ` · <b class="amber">${needsText(c)}</b>` : "";
    return `<div class="tl">${head}<div class="c-sum">addressed ${c.addressed}${needs}${c.waiting ? ` · ${c.waiting} waiting` : ""}</div>${rows}</div>`;
  }

  function renderBody() {
    const s = session();
    if (!s) { closeTerminal(); return; }
    const body = $("body");
    body.classList.toggle("term-body", tab === "terminal");
    if (tab === "terminal") {
      const alive = !["sleeping", "ended", "failed", "finished"].includes(outcomeOf(s));
      if (!term.host || term.id !== s.id || (alive && !term.alive)) {
        term.alive = alive;
        body.innerHTML = '<div class="term" id="term"></div>';
        openTerminal(s.id);
      }
      return;
    }
    closeTerminal();
    const html = tab === "comments" ? commentsHtml(s) : activityHtml(s);
    if (html === bodyJson) return;
    const pinned = body.scrollTop + body.clientHeight >= body.scrollHeight - 40;
    const fresh = bodyJson === "";
    bodyJson = html;
    body.innerHTML = html;
    if (tab === "comments") {
      if (fresh) body.scrollTop = 0;
    } else if (pinned) body.scrollTop = body.scrollHeight;
  }

  const term = { xterm: null, fit: null, ws: null, id: "", host: null, alive: false };

  function openTerminal(id) {
    closeTerminal();
    term.id = id;
    term.host = $("term");
    term.xterm = new window.Terminal({
      cursorBlink: true, fontSize: 13,
      fontFamily: '"JetBrains Mono", Menlo, monospace',
      theme: { background: "#04070c", foreground: "#d9f3ff", cursor: "#3fd4ff", selectionBackground: "#3fd4ff44" },
    });
    term.fit = new window.FitAddon.FitAddon();
    term.xterm.loadAddon(term.fit);
    term.xterm.open(term.host);
    const send = (msg) => term.ws && term.ws.readyState === 1 && term.ws.send(JSON.stringify(msg));
    const proto = location.protocol === "https:" ? "wss" : "ws";
    term.ws = new WebSocket(`${proto}://${location.host}/ws/terminal/${encodeURIComponent(id)}`);
    term.ws.binaryType = "arraybuffer";
    const mine = term.ws;
    mine.onclose = () => setTimeout(() => { if (term.ws === mine && term.id === id) openTerminal(id); }, 1000);
    term.ws.onopen = () => { term.fit.fit(); send({ type: "resize", rows: term.xterm.rows, cols: term.xterm.cols }); };
    term.ws.onmessage = (e) => term.xterm.write(new Uint8Array(e.data));
    term.xterm.onData((data) => send({ type: "input", data }));
    term.xterm.attachCustomKeyEventHandler((e) => {
      if (e.key !== "Enter" || !e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) return true;
      if (e.type === "keydown") send({ type: "input", data: "\x1b[13;5u" });
      return false;
    });
    term.xterm.onResize(({ rows, cols }) => send({ type: "resize", rows, cols }));
    term.xterm.focus();
  }

  function closeTerminal() {
    if (term.ws) term.ws.close();
    if (term.xterm) term.xterm.dispose();
    term.ws = term.xterm = term.fit = term.host = null;
    term.id = "";
  }
  window.addEventListener("resize", () => term.fit && term.fit.fit());

  function render() {
    if (!state) return;
    nukeWatch();
    $("setup").hidden = state.configured;
    $("app").hidden = !state.configured;
    if (!state.configured) return;
    const s = session();
    renderHome(false);
    const justWaiting = s && outcomeOf(s) === "waiting" && !wasWaiting[s.id];
    state.sessions.forEach((x) => { wasWaiting[x.id] = outcomeOf(x) === "waiting"; });

    const rail = JSON.stringify([state.nukes, state.cycle, state.issues, state.sessions.map((x) => [x.id, x.title, x.phase, outcomeOf(x), x.activity, x.approved, x.comments, x.origin]), state.error, filter, startAs, agentView, selected, [...starting], message, state.groups, state.queue, [...expanded], state.slotsUsed]);
    if (rail !== railJson) { railJson = rail; renderRail(); }
    const head = JSON.stringify([s && [s.id, s.origin, s.title, s.phase, outcomeOf(s), s.prUrl, s.approved, s.attention, s.comments, s.factory, checking, confirming, [...approving], [...waking], tab], tab, selected]);
    if (head !== headJson) { headJson = head; renderHead(); }
    renderBody();
    homeTerminalSync();
    renderNextUp();
  }

  async function send(payload) {
    const s = session();
    if (!s) return;
    try { await api(`/api/sessions/${encodeURIComponent(s.id)}/send`, payload); } catch (e) { message = e.message; render(); }
    await refreshActivity();
  }

  function select(id) {
    if (window.cycleOverviewOff) window.cycleOverviewOff();
    selected = id;
    store.set("selected", id);
    tab = "activity";
    const picked = state && state.sessions.find((s) => s.id === id);
    if (picked && ["sleeping", "ended"].includes(outcomeOf(picked))) wake(id);
    bodyJson = "";
    headJson = "";
    railJson = "";
    activity = { feed: [], question: null, unavailable: false };
    refreshActivity().then(() => { const b = $("body"); b.scrollTop = b.scrollHeight; });
    render();
  }

  async function start(id, resume, base, force) {
    starting.add(id);
    message = "";
    render();
    try {
      state = await api("/api/start", { issueId: id, mode: startAs, resume, base: base || "", force: !!force });
      if (state.sessions.some((x) => x.id === id)) select(id);
      else if ((state.queue || []).some((q) => q.id === id)) message = `${id} is queued: ${state.slotsUsed}/${state.maxBuilders} builders are running.`;
    } catch (e) {
      if (e.data?.notYours && !force && confirm(`${e.message} Start a builder on it anyway?`)) {
        starting.delete(id);
        return start(id, resume, base, true);
      }
      message = `Start ${id}: ${e.message}`;
    } finally {
      starting.delete(id);
      railJson = "";
      render();
    }
  }

  async function startReady(parentId) {
    starting.add(parentId);
    message = "";
    render();
    try {
      state = await api(`/api/groups/${encodeURIComponent(parentId)}/start-ready`, { mode: startAs });
    } catch (e) {
      message = /not found/i.test(e.message) ? "Restart Cycle Control to enable Start ready." : `Start ready ${parentId}: ${e.message}`;
    } finally {
      starting.delete(parentId);
      railJson = "";
      render();
    }
  }

  document.addEventListener("click", async (e) => {
    const t = e.target.closest("[data-open],[data-start],[data-resume],[data-startready],[data-toggle],[data-cancelq],[data-filter],[data-agentview],[data-startas],[data-tab],[data-key],[data-opt],[data-approve],[data-changes],[data-resolved],[data-comments],[data-checknow],[data-postreply],[data-dismiss],[data-wake],[data-answer],[data-gowith],[data-terminal],[data-nuke],[data-nukego],[data-nukeclose],[data-nukeretry],[data-nukedismiss],[data-nxstart],#nx-tab,#nx-refresh,#nx-auto,#m-stop,#m-nuke,#send,summary");
    if (!t) return;
    const d = t.dataset;
    if (t.tagName === "SUMMARY") {
      const det = t.parentElement;
      requestAnimationFrame(() => { det.open ? openTools.add(det.dataset.key) : openTools.delete(det.dataset.key); });
      return;
    }
    if (d.nxstart) return startNextUp(d.nxstart);
    if (t.id === "nx-tab") return setNextUpOpen(!nextUpOpen);
    if (t.id === "nx-refresh") return askNextUp(true);
    if (t.id === "nx-auto") return setAutoPickup(t.checked);
    if (d.nukeretry) { toasted.delete(d.nukeretry); return nukeAsk(d.nukeretry); }
    if (d.nukedismiss) { state = await api(`/api/nukes/${encodeURIComponent(d.nukedismiss)}/dismiss`, {}); railJson = ""; return render(); }
    if (d.nuke) return nukeAsk(d.nuke);
    if (d.nukego) return nukeGo(d.nukego);
    if (d.nukeclose !== undefined) return nukeClose();
    if (t.id === "m-nuke") return nukeAsk(selected);
    if (d.open) return select(d.open);
    if (d.toggle) {
      if (e.target.closest("a, button")) return;
      expanded.has(d.toggle) ? expanded.delete(d.toggle) : expanded.add(d.toggle);
      store.set("expanded", [...expanded]);
      railJson = "";
      return render();
    }
    if (d.startready) return startReady(d.startready);
    if (d.cancelq) {
      state = await api(`/api/queue/${encodeURIComponent(d.cancelq)}/cancel`, {});
      railJson = "";
      return render();
    }
    if (d.start) return start(d.start, false, d.base);
    if (d.resume) return start(d.resume, true);
    if (d.filter) { filter = d.filter; store.set("filter", filter); return render(); }
    if (d.agentview) { agentView = d.agentview; store.set("agentView", agentView); railJson = ""; return render(); }
    if (d.startas) { startAs = d.startas; store.set("startAs", startAs); return render(); }
    if (d.tab) {
      tab = d.tab; bodyJson = ""; headJson = "";
      const picked = d.tab === "terminal" && state && state.sessions.find((s) => s.id === selected);
      if (picked && ["sleeping", "ended", "failed"].includes(outcomeOf(picked)) && !waking.has(selected)) wake(selected);
      return render();
    }
    if (d.checknow) {
      checking = true; bodyJson = ""; render();
      try { state = await api("/api/comments/poll", {}); } catch (e) { message = e.message; }
      checking = false; bodyJson = ""; railJson = "";
      return render();
    }
    if (d.comments) {
      selected = d.comments;
      store.set("selected", selected);
      tab = "comments";
      bodyJson = ""; headJson = ""; railJson = "";
      return render();
    }
    if (d.terminal) {
      selected = d.terminal; store.set("selected", selected); tab = "terminal"; bodyJson = ""; headJson = "";
      const picked = state && state.sessions.find((s) => s.id === selected);
      if (picked && ["sleeping", "ended", "failed"].includes(outcomeOf(picked)) && !waking.has(selected)) wake(selected);
      return render();
    }
    if (d.answer || d.gowith) {
      const key = d.answer || d.gowith;
      const text = d.gowith ? `Go with option ${d.n}: ${d.label}` : (drafts[key] ?? (document.querySelector(`[data-draft="${CSS.escape(key)}"]`) || {}).value ?? "");
      try {
        state = await api(`/api/sessions/${encodeURIComponent(selected)}/comments/${encodeURIComponent(key)}/answer`, { text });
        delete drafts[key];
        if (state.woken === "queued") message = `${selected} is queued to wake: ${slotLimits(state)}. It gets your answer when it starts.`;
      } catch (e) {
        message = /not found/i.test(e.message) ? "Restart Cycle Control to enable answering the builder." : e.message;
      }
      bodyJson = ""; railJson = "";
      return render();
    }
    if (d.postreply || d.dismiss) {
      const key = d.postreply || d.dismiss;
      const path = d.postreply ? "reply" : "dismiss";
      try {
        state = await api(`/api/sessions/${encodeURIComponent(selected)}/comments/${encodeURIComponent(key)}/${path}`, d.postreply ? { body: drafts[key] ?? (document.querySelector(`[data-draft="${CSS.escape(key)}"]`) || {}).value ?? "", resolve: t.dataset.resolve === "1" } : {});
        delete drafts[key];
      } catch (e) {
        message = /not found/i.test(e.message) ? "Restart Cycle Control to enable comment replies." : e.message;
      }
      bodyJson = ""; railJson = "";
      return render();
    }
    if (d.resolved) {
      state = await api(`/api/sessions/${encodeURIComponent(d.resolved)}/clear-attention`, {});
      bodyJson = "";
      return render();
    }
    if (d.changes) return requestChanges();
    if (d.approve) return approve(d.approve);
    if (d.wake) return wake(d.wake, !!d.force);
    if (d.key) return send({ key: d.key });
    if (d.opt) return d.kind === "text" ? send({ text: d.opt }) : send({ key: d.opt });
    if (t.id === "m-stop") { state = await api(`/api/sessions/${encodeURIComponent(selected)}/stop`, {}); return render(); }
  });

  function requestChanges() {
    const draft = "We need to change some of the code: ";
    tab = "terminal";
    bodyJson = "";
    headJson = "";
    render();
    const started = Date.now();
    const typeDraft = () => {
      if (term.ws && term.ws.readyState === 1) return term.ws.send(JSON.stringify({ type: "input", data: draft }));
      if (Date.now() - started < 5000) setTimeout(typeDraft, 200);
    };
    typeDraft();
  }


  // The builder's own record of its PR can lag (it only lands with `phase.sh human <url>`); the comment watcher
  // finds the PR by branch, so use that when the builder has not said yet.
  function knownPrUrl(s) {
    const c = s.comments;
    if (!c || !c.hasPr || !c.repoUrl || !c.prNumber) return "";
    return `${c.repoUrl}/pull/${c.prNumber}`;
  }
  function planOf(s) {
    const st = (s.comments && s.comments.status) || {};
    const queued = approvedOf(s);
    const unq = unqueuedOf(s).length || 1;
    const prs = unq === 1 ? "1 PR" : `${unq} PRs`;
    if (noQueueOf(s)) {
      return s.slackLink
        ? { mode: "done", title: "Posted in Slack, merge it yourself once approved", note: "This repo has no merge queue, so there is no label to add. You posted it in Slack:" }
        : { mode: "slack", title: "PR needs you: review it and post it", note: "This repo has no merge queue. The button only posts the PR links to Slack.", button: "Post to Slack", busy: "Posting to Slack…" };
    }
    if (queued && waitingInQueueOf(s)) return { mode: "wait", title: "In the merge queue", note: "Every PR is approved and queued. Nothing to do." };
    if (queued && s.slackLink) return { mode: "done", title: "Added to the merge queue by you", note: "mergequeue is on, and it is posted in Slack:" };
    if (queued) return { mode: "slack", title: "In the merge queue, not posted in Slack yet", note: "mergequeue is already on. The button only posts the PR links to Slack; no labels change.", button: "Post to Slack", busy: "Posting to Slack…" };
    const fresh = partialOf(s) ? "New PRs came in after you approved. " : "";
    const holding = !st.approved && (st.blocking || []).length ? (st.blocking || []).map((b) => "@" + b).join(", ") : "";
    if (holding && !postedOf(s)) {
      return { mode: "both", title: `Ready for your approval: ${holding} still to re-review`, note: `You have not posted this to Slack or queued it, so it needs your approval. The comments are addressed. Approving adds mergequeue and posts the links to Slack; Aviator holds the PR until ${holding} approves.`, button: "Approve: add mergequeue and post to Slack", busy: "Approving…" };
    }
    if (s.slackLink || st.approved) {
      const why = s.slackLink ? "It is already posted in Slack." : "A reviewer already approved it.";
      return { mode: "label", title: `${fresh || ""}Add the mergequeue label`, note: `${fresh}${why} The button adds mergequeue to ${prs} and posts nothing to Slack.`, button: "Add mergequeue label", busy: "Adding label…" };
    }
    return { mode: "both", title: `${fresh}PR needs you: review it and approve`, note: `${fresh}The button adds mergequeue to ${prs} and posts the links to Slack, leaving out any PR a reviewer has already approved.`, button: "Approve: add mergequeue and post to Slack", busy: "Approving…" };
  }
  const labelOnlyOf = (s) => planOf(s).mode === "label";

  async function approve(id) {
    if (confirming !== id) {
      confirming = id;
      clearTimeout(confirmTimer);
      confirmTimer = setTimeout(() => { confirming = ""; bodyJson = ""; render(); }, 4000);
      bodyJson = "";
      return render();
    }
    confirming = "";
    approving.add(id);
    message = "";
    bodyJson = "";
    render();
    try {
      state = await api(`/api/sessions/${encodeURIComponent(id)}/approve`, { labelOnly: labelOnlyOf(state.sessions.find((x) => x.id === id) || {}) });
    } catch (e) {
      message = /^(404 )?Not Found$/i.test(e.message) ? "Restart Cycle Control to enable Approve." : `Approve failed: ${e.message}`;
    } finally {
      approving.delete(id);
      railJson = "";
      bodyJson = "";
      render();
    }
  }

  async function wake(id, force = false) {
    waking.add(id);
    message = "";
    bodyJson = "";
    render();
    try {
      state = await api(`/api/sessions/${encodeURIComponent(id)}/wake`, { force });
      if ((state.queue || []).some((q) => q.id === id)) message = `${id} is queued: ${slotLimits(state)}. It wakes when a slot frees.`;
    } catch (e) {
      message = /not found/i.test(e.message) ? "Restart Cycle Control to enable Wake." : `Wake ${id}: ${e.message}`;
    } finally {
      waking.delete(id);
      railJson = "";
      bodyJson = "";
      render();
    }
  }

  let nuking = null;

  function nukeRender() {
    const m = $("modal");
    if (!nuking) { m.hidden = true; m.innerHTML = ""; return; }
    const n = nuking;
    let body = "";
    if (n.loading) body = "<p>Checking what would be lost…</p>";
    else if (n.error) body = `<p class="err-text">${esc(n.error)}</p>`;
    else if (n.steps) {
      const NAMES = { builder: "Builder", pr: "PR", linear: "Linear", worktree: "Worktree", board: "Board row" };
      body = `<ul>${n.steps.map((st) => `<li class="${st.ok ? (st.skipped ? "skip" : "ok") : "bad"}">${st.ok ? (st.skipped ? "–" : "✓") : "✗"} ${esc(NAMES[st.step] || st.step)}: ${esc(st.detail)}</li>`).join("")}</ul>`;
    } else {
      const p = n.preview;
      const items = [];
      items.push(p.builder ? `End the ${esc(p.builder)} builder and forget it` : p.queued ? "Remove it from the queue" : "No builder to end");
      items.push(p.pr && p.pr.state === "OPEN" ? `Close PR #${p.pr.number}` : p.pr ? `PR #${p.pr.number} is already ${esc(p.pr.state.toLowerCase())}, left alone` : p.prError ? `Could not look up the PR: ${esc(p.prError)}` : "No PR to close");
      items.push(n.unassign === false ? `Leave ${esc(p.id)} assigned on Linear` : `Unassign ${esc(p.id)} on Linear (status unchanged)`);
      if (p.worktree) items.push(`Stop containers and remove the worktree ${esc(p.worktree)}`);
      else if (p.worktreeRefused) items.push(`Worktree refused: ${esc(p.worktreeRefused)}`);
      else items.push("No worktree to remove");
      items.push("Remove its row from the board");
      const loss = [];
      if (p.uncommitted) loss.push(`<li class="loss">${p.uncommitted} uncommitted change${p.uncommitted === 1 ? "" : "s"} would be lost</li>`);
      if (p.unpushed) loss.push(`<li class="loss">${p.unpushed} unpushed commit${p.unpushed === 1 ? "" : "s"} would be lost</li>`);
      body = `<ul>${items.map((i) => `<li>${i}</li>`).join("")}${loss.join("")}</ul>
        <label class="switch"><input type="checkbox" data-nukeunassign="1" ${n.unassign === false ? "" : "checked"}> Unassign from ticket</label>`;
    }
    const done = !!n.steps;
    const actions = done || n.error
      ? `<div class="actions"><button class="ghost" data-nukeclose="1">Close</button></div>`
      : `<div class="actions"><button class="ghost" data-nukeclose="1">Cancel</button><button class="send danger" data-nukego="${esc(n.id)}" ${n.loading || n.busy ? "disabled" : ""}>${n.busy ? "Nuking…" : `Nuke ${esc(n.id)}`}</button></div>`;
    m.innerHTML = `<div class="box"><h2>${done ? "Nuked" : "Nuke"} ${esc(n.id)}</h2><p class="muted">${esc(n.title || "")}</p>${body}${actions}</div>`;
    m.hidden = false;
  }

  async function nukeAsk(id) {
    const s = state && state.sessions.find((x) => x.id === id);
    nuking = { id, title: s ? s.title : "", loading: true, unassign: true };
    nukeRender();
    try {
      nuking.preview = await api(`/api/sessions/${encodeURIComponent(id)}/nuke-preview`);
    } catch (e) {
      nuking.error = /not found/i.test(e.message) ? "Restart Cycle Control to enable Nuke." : e.message;
    }
    nuking.loading = false;
    nukeRender();
  }

  async function nukeGo(id) {
    if (!nuking || nuking.id !== id) return;
    const unassign = nuking.unassign !== false;
    nukeClose();
    if (selected === id) { selected = ""; store.set("selected", ""); }
    try {
      state = await api(`/api/sessions/${encodeURIComponent(id)}/nuke`, { unassign });
    } catch (e) {
      message = `Nuke ${id}: ${e.message}`;
    }
    railJson = ""; headJson = ""; bodyJson = "";
    render();
  }

  document.addEventListener("change", (e) => {
    if (e.target.matches("[data-nukeunassign]") && nuking) { nuking.unassign = e.target.checked; nukeRender(); }
  });

  const toasted = new Set();
  function toast(text, bad) {
    const box = $("toasts");
    const el = document.createElement("div");
    el.className = `toast ${bad ? "bad" : ""}`;
    el.textContent = text;
    box.appendChild(el);
    setTimeout(() => el.remove(), bad ? 12000 : 5000);
  }

  function nukeCard(n) {
    const steps = n.steps.map((st) => `<span class="${st.ok ? (st.skipped ? "skip" : "ok") : "bad"}">${esc(st.step)}</span>`).join(" ");
    const now = n.current ? `<span class="live">${esc(n.current)}…</span>` : "";
    const failed = n.done && n.failed.length
      ? `<div class="chip nuke-bad" title="${esc(n.failed.map((f) => `${f.step}: ${f.detail}`).join("\n"))}">Nuke incomplete: ${esc(n.failed.map((f) => f.step).join(", "))}</div>
         <div class="nuke-why">${n.failed.map((f) => `<div><b>${esc(f.step)}</b> ${esc(f.detail)}</div>`).join("")}</div>
         <div class="actions"><button class="go" data-nukeretry="${esc(n.id)}">Retry nuke</button><button class="go off" data-nukedismiss="${esc(n.id)}">Dismiss</button></div>`
      : "";
    return `<div class="agent nuking ${n.done && !n.ok ? "failed" : ""}">
      <div class="a-top"><span class="dot err"></span><span class="id">${esc(n.id)}</span><span class="t" title="${esc(n.title)}">${esc(n.title)}</span></div>
      <div class="a-meta"><b>${n.done ? (n.ok ? "Nuked" : "Nuke failed") : "Nuking…"}</b>${now}</div>
      <div class="nuke-steps">${steps}</div>
      ${failed}
    </div>`;
  }

  const dismissing = new Set();

  function nukeWatch() {
    for (const n of Object.values(state.nukes || {})) {
      if (!n.done) continue;
      if (n.ok) {
        if (!toasted.has(n.id)) toast(`${n.id} nuked`);
        toasted.add(n.id);
        if (!dismissing.has(n.id)) {
          dismissing.add(n.id);
          api(`/api/nukes/${encodeURIComponent(n.id)}/dismiss`, {}).catch(() => dismissing.delete(n.id));
        }
        continue;
      }
      if (toasted.has(n.id)) continue;
      toasted.add(n.id);
      {
        toast(`${n.id} nuke incomplete: ${n.failed.map((f) => `${f.step} (${f.detail})`).join("; ")}`, true);
      }
    }
  }

  function nukeClose() {
    nuking = null;
    nukeRender();
  }

  document.addEventListener("input", (e) => {
    const area = e.target.closest("[data-draft]");
    if (area) drafts[area.dataset.draft] = area.value;
  });

  $("setup-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      state = await api("/api/settings", { linearApiKey: $("setup-key").value });
      $("setup-error").textContent = state.error || "";
      render();
    } catch (err) {
      $("setup-error").textContent = err.message;
    }
  });

  async function refreshActivity() {
    if (!selected || !session()) return;
    try {
      const data = await api(`/api/sessions/${encodeURIComponent(selected)}/activity`);
      activity = { ...data, unavailable: false };
    } catch (e) {
      activity = { feed: [], question: null, unavailable: true };
    }
    render();
  }

  window.cycleInfo = (s) => {
    const c = s.comments || {};
    const stage = shownStage(s);
    const bucket = isMerged(s) ? "merged" : agentBucket(s);
    const notes = [];
    if (approvedOf(s)) notes.push(noQueueOf(s) ? "You posted it in Slack" : "You added mergequeue");
    else if (s.slackLink) notes.push("You posted it in Slack");
    if (c.needsYou) notes.push(`${c.needsYou} comment${c.needsYou > 1 ? "s" : ""} need you`);
    if (c.addressed) notes.push(`addressed ${c.addressed}`);
    if (c.waiting) notes.push(`${c.waiting} waiting`);
    if (shownLane(s)) notes.push(shownLane(s));
    if (c.gaveUp) notes.push("builder gave up");
    if (c.conflictStuck) notes.push("conflict stuck");
    if (c.roundsPaused) notes.push("review rounds paused");
    if (c.stuck && c.stuck.who === "you") notes.push("stuck on you");
    return { bucket, headline: stage ? stage.headline : "", tone: stage ? stage.tone : "", queued: approvedOf(s), slack: !!s.slackLink || (approvedOf(s) && noQueueOf(s)), notes, merged: isMerged(s) };
  };
  window.cycleMergeLabels = MERGE_LABELS;
  window.cycleState = () => state;
  window.cycleSelect = select;
  window.cycleSelected = () => selected && session();
  window.cycleRender = () => { headJson = ""; bodyJson = ""; render(); };
  let assetsVersion = "";
  async function poll() {
    try {
      state = await api("/api/state");
      // The app's own files changed (an edit or an update): load them instead of running the old ones.
      if (state.assets && assetsVersion && state.assets !== assetsVersion) return location.reload();
      assetsVersion = state.assets || assetsVersion;
      render();
      await refreshActivity();
    } catch {}
  }
  // The server remembers these across restarts; the page's own storage is only a first guess.
  fetch("/api/prefs").then((r) => r.json()).then((p) => {
    if (p.agentView) agentView = p.agentView === "open" ? "open" : "done";
    railJson = ""; bodyJson = "";
    if (state) render();
  }).catch(() => {});
  poll();
  setInterval(poll, 1500);
  setInterval(() => { railJson = ""; bodyJson = ""; render(); }, 20000);
})();
