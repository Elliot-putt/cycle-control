(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const NODE_W = 236, NODE_H = 136, GAP_X = 70, ROW_H = 200, HEAD_W = 250, PAD = 40;
  const view = { x: 0, y: 0, k: 1 };
  let on = false, fitted = false, json = "", dispatching = "";

  const outcomeOf = (s) => s.outcome || s.health;

  function tone(pr) {
    if (pr.merged) return ["merged", "Merged"];
    if (pr.open === false) return ["closed", "Closed"];
    if (pr.conflicting) return ["bad", "Conflicts"];
    if (pr.ci === "FAILURE" || pr.ci === "ERROR") return [pr.approved ? "warn" : "bad", pr.approved ? "Approved, CI failed" : "CI failed"];
    if (pr.unresolved) return ["warn", `${pr.unresolved} open thread${pr.unresolved > 1 ? "s" : ""}`];
    const queued = (pr.labels || []).some((l) => (window.cycleMergeLabels || []).includes(l));
    if (queued) return ["good", pr.ci === "SUCCESS" ? "In merge queue" : "In merge queue, CI running"];
    if (pr.approved && pr.ci === "SUCCESS") return ["good", "Approved, CI green"];
    if (pr.approved) return ["good", "Approved, CI running"];
    if (pr.ci === "PENDING" || pr.ci === "EXPECTED" || !pr.ci) return ["info", pr.ci ? "CI running" : "Checking"];
    return ["info", "Ready for review"];
  }

  function rows() {
    const state = window.cycleState && window.cycleState();
    if (!state) return [];
    const nuked = new Set(Object.values(state.nukes || {}).map((n) => n.id));
    return state.sessions
      .filter((s) => !s.finished && !nuked.has(s.id))
      .map((s) => ({ s, prs: (s.comments || {}).prs || [] }));
  }

  function build() {
    const list = rows();
    const world = $("ov-world");
    let html = "", lines = "";
    list.forEach(({ s, prs }, r) => {
      const y = PAD + r * ROW_H;
      const o = outcomeOf(s);
      const info = window.cycleInfo(s);
      const notes = info.notes.map((n) => `<i>${esc(n)}</i>`).join("");
      html += `<div class="ov-head b-${esc(info.bucket)}" style="left:${PAD}px;top:${y}px;width:${HEAD_W}px;height:${NODE_H}px" data-ovopen="${esc(s.id)}">
        <div class="ov-h-top"><b class="mono">${esc(s.id)}</b><em class="bk">${esc({ needs: "Needs you", review: "Ready for review", working: "Working", parked: "Parked", merged: "Merged" }[info.bucket] || info.bucket)}</em></div>
        <span class="ov-t">${esc(s.title)}</span>
        ${info.headline ? `<div class="ov-hl">${esc(info.headline)}</div>` : ""}
        <div class="ov-notes">${notes}</div>
        <small class="mono">${esc(o)} · ${esc(s.phase || "")}</small></div>`;
      const items = prs.length ? prs : [{ none: true }];
      items.forEach((p, i) => {
        const x = PAD + HEAD_W + GAP_X + i * (NODE_W + GAP_X);
        const [t, label] = p.none ? ["none", "No PR yet"] : tone(p);
        const failing = (p.failing || []).slice(0, 2).map((f) => `<i>${esc(f)}</i>`).join("");
        html += `<div class="ov-node t-${t}" style="left:${x}px;top:${y}px;width:${NODE_W}px;height:${NODE_H}px">
          <div class="ov-n-top"><b class="mono">${p.none ? "—" : "#" + esc(p.number)}</b>${p.draft ? "<em>draft</em>" : ""}${p.owner ? `<em>${esc(p.owner)}</em>` : ""}</div>
          <div class="ov-n-state">${esc(label)}</div>
          <div class="ov-n-fail">${failing}</div>
          <div class="ov-n-act">
            ${p.url ? `<a href="${esc(p.url)}" target="_blank" rel="noopener">Open PR ↗</a>` : ""}
            ${p.merged || p.open === false ? "" : `<button data-ovdispatch="${esc(s.id)}" data-ovpr="${esc(p.number || "")}" data-ovhint="${esc(label + (failing ? ": " + (p.failing || []).join(", ") : ""))}">Dispatch</button>`}
          </div></div>`;
        if (i > 0) {
          const x1 = x - GAP_X, x2 = x, my = y + NODE_H / 2;
          lines += `<path d="M${x1} ${my} L${x2 - 6} ${my}" /><path class="head" d="M${x2 - 8} ${my - 5} L${x2} ${my} L${x2 - 8} ${my + 5}" />`;
        }
      });
      lines += `<path class="dash" d="M${PAD + HEAD_W} ${y + NODE_H / 2} L${PAD + HEAD_W + GAP_X} ${y + NODE_H / 2}" />`;
    });
    const w = PAD * 2 + HEAD_W + GAP_X + Math.max(1, ...list.map(({ prs }) => prs.length)) * (NODE_W + GAP_X);
    const h = PAD * 2 + list.length * ROW_H;
    world.style.width = w + "px";
    world.style.height = h + "px";
    world.innerHTML = `<svg width="${w}" height="${h}">${lines}</svg>${html}`;
    $("ov-count").textContent = `${list.length} open session${list.length === 1 ? "" : "s"}`;
    $("ov-empty").hidden = list.length > 0;
    return { w, h };
  }

  function apply() { $("ov-world").style.transform = `translate(${view.x}px,${view.y}px) scale(${view.k})`; }

  function fit() {
    const box = $("ov-canvas").getBoundingClientRect();
    const { w, h } = build();
    view.k = Math.min(1, Math.max(0.25, Math.min(box.width / w, box.height / Math.min(h, 900))));
    view.x = 10; view.y = 10;
    apply();
  }

  function render() {
    if (!on) return;
    const state = window.cycleState && window.cycleState();
    if (!state) return;
    const key = JSON.stringify([rows().map(({ s, prs }) => [s.id, s.title, s.phase, outcomeOf(s), prs, window.cycleInfo(s)]), dispatching]);
    if (key === json) return;
    json = key;
    if (!fitted) { fitted = true; fit(); } else build();
  }

  function show(flag) {
    on = flag;
    $("overview").hidden = !flag;
    if (flag) { $("empty").hidden = true; $("panel").hidden = true; }
    else window.cycleRender && window.cycleRender();
    $("ov-btn").classList.toggle("on", flag);
    json = "";
    render();
  }

  $("ov-btn").addEventListener("click", () => show(!on));
  $("ov-fit").addEventListener("click", () => { json = ""; fitted = false; render(); });

  const canvas = $("ov-canvas");
  canvas.addEventListener("wheel", (e) => {
    e.preventDefault();
    const box = canvas.getBoundingClientRect();
    const px = e.clientX - box.left, py = e.clientY - box.top;
    if (e.ctrlKey || e.metaKey) {
      const k = Math.min(2.5, Math.max(0.15, view.k * Math.exp(-e.deltaY * 0.01)));
      view.x = px - ((px - view.x) / view.k) * k;
      view.y = py - ((py - view.y) / view.k) * k;
      view.k = k;
    } else { view.x -= e.deltaX; view.y -= e.deltaY; }
    apply();
  }, { passive: false });
  let drag = null;
  canvas.addEventListener("pointerdown", (e) => {
    if (e.target.closest("a,button,textarea,[data-ovopen]")) return;
    drag = { x: e.clientX - view.x, y: e.clientY - view.y };
    canvas.setPointerCapture(e.pointerId);
    canvas.classList.add("grab");
  });
  canvas.addEventListener("pointermove", (e) => { if (drag) { view.x = e.clientX - drag.x; view.y = e.clientY - drag.y; apply(); } });
  const release = () => { drag = null; canvas.classList.remove("grab"); };
  canvas.addEventListener("pointerup", release);
  canvas.addEventListener("pointercancel", release);

  document.addEventListener("click", async (e) => {
    const open = e.target.closest("[data-ovopen]");
    if (open) { show(false); window.cycleSelect && window.cycleSelect(open.dataset.ovopen); return; }
    const d = e.target.closest("[data-ovdispatch]");
    if (d) {
      dispatching = d.dataset.ovdispatch;
      const num = d.dataset.ovpr ? `PR #${d.dataset.ovpr}` : "the PR";
      $("ov-dispatch").hidden = false;
      $("ov-d-title").textContent = `Dispatch ${dispatching} on ${num}`;
      $("ov-d-text").value = `Pick up ${num} (${d.dataset.ovhint}). Fix what is blocking it, push, and tell me when it is ready.`;
      $("ov-d-text").focus();
      return;
    }
    if (e.target.id === "ov-d-cancel") { dispatching = ""; $("ov-dispatch").hidden = true; }
    if (e.target.id === "ov-d-send") {
      const id = dispatching, text = $("ov-d-text").value.trim();
      if (!id || !text) return;
      $("ov-d-send").disabled = true;
      try {
        const res = await fetch(`/api/sessions/${encodeURIComponent(id)}/send`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
        if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
        $("ov-d-err").textContent = "";
        dispatching = ""; $("ov-dispatch").hidden = true;
      } catch (err) { $("ov-d-err").textContent = err.message; }
      $("ov-d-send").disabled = false;
    }
  });

  window.cycleOverviewOff = () => { if (on) { on = false; $("overview").hidden = true; $("ov-btn").classList.remove("on"); } };
  window.cycleOverviewRender = render;
  setInterval(render, 1500);
})();
