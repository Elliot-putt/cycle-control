(function (root) {
  function create(getState) {
    const outcomeOf = (s) => s.outcome || s.health;
    const MERGE_LABELS = ["mergequeue", "Merge Queue: Good to Go"];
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
      return !c.needsYou && !c.waitingHuman && !c.gaveUp && !factoryHolding(s);
    };
    const isMerged = (s) => !!(s.comments && s.comments.status && s.comments.status.merged);
    const botHeldReady = (s) => {
      const c = s.comments || {};
      if (!(c.waiting > 0) || c.waitingHuman > 0 || c.needsYou > 0 || c.gaveUp || c.conflictStuck || s.attention) return false;
      if (factoryHolding(s) || blockedBase(s) || reportOf(s) || escalatedOf(s) || waitingOf(s) || approvedOf(s) || postedOf(s) || isMerged(s)) return false;
      const o = outcomeOf(s);
      if (o === "failed" || o === "ended" || o === "finished" || o === "done") return false;
      const live = liveOf(s);
      return live.length > 0 && live.every((p) => p.ci === "SUCCESS" && !p.conflicting);
    };
    const isReviewOnly = (s) => {
      const stage = s.comments && s.comments.stage;
      const c = s.comments || {};
      if (factoryHolding(s) || blockedBase(s) || reportOf(s)) return false;
      if (!(s.prUrl || knownPrUrl(s)) || approvedOf(s) || postedOf(s) || isMerged(s)) return false;
      const o = outcomeOf(s);
      if (o === "failed" || o === "ended" || o === "finished" || o === "done") return false;
      if (c.needsYou > 0 || (c.waiting > 0 && !botHeldReady(s)) || s.attention) return false;
      if (stage && stage.code === "awaiting_re_review") return true;
      return !stage || stage.tone === "review" || stage.tone === "work" || botHeldReady(s);
    };

    const regressionOf = (s) => (s.regression && s.regression.kind ? s.regression : null);
    const regressionProblem = (s) => !!(s.finished && regressionOf(s) && regressionOf(s).kind === "problem");
    const regressionBadge = (s) => {
      const r = regressionOf(s);
      if (!r || r.kind === "problem") return null;
      if (r.kind === "awaiting") return { text: "Awaiting regression check", tone: "waiting" };
      return { text: r.kind === "passed" ? "Regression passed" : "Regression skipped", tone: "quiet" };
    };
    const regressionStage = (s) => {
      if (!regressionProblem(s)) return null;
      const r = regressionOf(s);
      const links = (r.links || []).map((l) => `${l.label}: ${l.url}`).join(" · ");
      return { tone: "need", code: "regression_" + r.state, headline: r.headline, next: `${r.reason} ${links}`.trim() };
    };

    function agentBucket(s) {
      const o = outcomeOf(s);
      const c = s.comments || {};
      if (regressionProblem(s)) return "needs";
      if (o === "failed" || o === "ended") return "needs";
      if (chiefAskOf(s) || (factoryHolding(s) && quietOf(s) && blockedRouteOf(s) !== "chief")) return "needs";
      const rep = reportOf(s);
      if (rep && rep.kind === "needs_decision" && (rep.owner === "elliot" || (rep.owner === "chief" && rep.chiefOpen === false))) return "needs";
      if (rep && rep.kind === "reworking" && !(c.needsYou > 0 || s.attention || c.gaveUp)) return "working";
      if (rep && !(c.needsYou > 0 || s.attention || c.gaveUp)) return "parked";
      if (blockedOnYou(s)) return "needs";
      if (c.needsYou > 0 || s.attention || c.gaveUp ||  c.conflictStuck || (c.stuck && c.stuck.who === "you")) return "needs";
      if (escalatedOf(s) || waitingOf(s)) return "parked";
      if (isReviewOnly(s) || readyToQueue(s)) return "review";
      if (c.waiting > 0 || o === "working") return "working";
      if (factoryHolding(s) && !approvedOf(s) && !isMerged(s)) return "working";
      if (approvedOf(s) || postedOf(s) || isMerged(s) || o === "sleeping" || s.phase === "human") return "parked";
      return "working";
    }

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
      if (!quietOf(s)) return READY_HOLD_STAGE;
      if (blockedRouteOf(s) === "chief") return { headline: "With the chief: builder stopped", tone: "wait" };
      return QUIET_HOLD_STAGE;
    };
    const chiefAskOf = (s) => ((((getState() || {}).factory) || {}).questions || []).find((q) => String(q.text || "").trim().startsWith(s.id));
    const escalatedOf = (s) => !!(s.factory && s.factory.enabled && s.factory.stage === "escalated" && s.comments && s.comments.hasPr && !isMerged(s) && !approvedOf(s));
    const waitingOf = (s) => !!(s.factory && s.factory.enabled && s.factory.stage === "waiting" && s.comments && s.comments.hasPr && !isMerged(s));
    const STOP_NAMES = { build: "Builder", review: "Review", intent: "Intent", blast: "Tripwire", security: "Security" };
    const overrideStage = (s) => {
      const regression = regressionStage(s);
      if (regression) return regression;
      const ask = chiefAskOf(s);
      if (ask) return { tone: "need", headline: "Waiting for your answer in Chief", next: String(ask.text).slice(0, 260) };
      const real = s.comments && s.comments.stage;
      if (real && factoryHolding(s) && (real.tone === "need" || real.code === "merge_conflicts")) return real;
      const f = s.factory || {};
      const reported = reportStage(s);
      if (reported) return reported;
      if (waitingOf(s)) {
        const prs = (f.waitingOn || []).map((n) => "#" + n).join(", ");
        return { tone: "wait", headline: `Waiting on ${prs} to merge`, next: `${STOP_NAMES[f.waitingRole] || "A check"} says this PR depends on ${prs}. ${String(f.reason || "").slice(0, 200)} Nothing for you to do: the factory carries on when it merges or closes.` };
      }
      if (real && real.code === "awaiting_re_review" && !factoryHolding(s) && !postedOf(s) && !approvedOf(s) && !isMerged(s)) {
        const who = (real.reviewers || []).map((r) => "@" + r).join(", ");
        return { tone: "review", headline: "Ready for your approval", next: `The comments are addressed and ${who} still has to re-review. You have not posted it to Slack or queued it, so it needs your approval: approve to add mergequeue and post it. Aviator holds the PR until ${who} approves.` };
      }
      if (!(s.comments && s.comments.hasPr) && (blockedSettled(s) || blockedWithChief(s))) {
        const pr = blockedPr(s);
        const who = blockedSettled(s) ? "settled by the chief" : "with the chief";
        return { tone: "wait", headline: pr ? `Waiting on #${pr} to merge` : who[0].toUpperCase() + who.slice(1), next: `${blockedReason(s)} (${who}). Nothing for you to do.` };
      }
      if (botHeldReady(s)) {
        const n = s.comments.waiting;
        const state = s.comments.roundsPaused ? "held after three rounds" : "open";
        return { tone: "review", headline: "Ready for your approval", next: `The factory's checks are done and CI is green on every PR. ${n} bot comment${n === 1 ? " is" : "s are"} ${state}; the builder picks ${n === 1 ? "it" : "them"} up in the background and fixes arrive as new commits. Approve now if you are happy.` };
      }
      if (escalatedOf(s)) {
        const name = STOP_NAMES[f.stoppedOn] || "Factory";
        return { tone: "wait", headline: `With the chief: ${name} decision`, next: `${String(f.reason || "").slice(0, 260)} The chief of staff settles it from your recorded decisions or asks you in Chief. The checks restart when it answers or when the builder pushes a new commit.` };
      }
      return null;
    };
    const checksPassedOf = (s) => {
      const f = s.factory || {};
      const p = f.prs || {};
      return !!(f.enabled && f.stage === "human" && p.total > 0 && p.done >= p.total && s.comments && s.comments.hasPr && !isMerged(s));
    };
    const afterChecksStage = (s) => {
      const real = s.comments && s.comments.stage;
      if (!checksPassedOf(s) || !real || real.tone !== "work" || real.code) return null;
      const c = s.comments;
      const bots = c.waiting - (c.waitingHuman || 0);
      const botNote = bots > 0 && !/review comment/.test(real.headline) ? ` ${bots} bot comment${bots === 1 ? " is" : "s are"} also being fixed.` : "";
      return {
        ...real,
        headline: `Checks passed earlier · ${real.headline}`,
        next: `The factory's own checks (build, review, intent, blast radius, security) already passed on this ticket. ${c.waiting > 0 ? "Review comments came in afterwards, so the builder is fixing them and pushing new commits." : "New commits have been pushed since (comment fixes, a rebase or a CI fix)."}${botNote} ${String(real.next || "").replace(/\s*Nothing for you to do\.?/, "")} It comes back to Ready for review once CI is green. You can approve now: Aviator only merges once CI is green.`.replace(/\s+/g, " "),
      };
    };
    const shownStage = (s) => overrideStage(s) || (factoryHolding(s) ? holdStage(s) : afterChecksStage(s) || (s.comments && s.comments.stage));
    const shownLane = (s) => (factoryHolding(s) ? "" : (s.comments && s.comments.lane) || "");
    const idleBlocked = (s) => !!(s.comments && !s.comments.hasPr && s.comments.idleReason);
    const blockedBase = (s) => idleBlocked(s) || (s.phase === "human" && !(s.comments && s.comments.hasPr) && /^needs you/i.test(s.note || ""));
    const blockedRouteOf = (s) => (s.comments && s.comments.blockedRoute) || "";
    const reportOf = (s) => (s.report && s.report.kind ? s.report : null);
    const reportRefs = (r) => (r.waitingOn || []).map((x) => (String(x).startsWith("https://") ? "#" + String(x).split("/").pop() : x)).join(", ");
    const reportStage = (s) => {
      const r = reportOf(s);
      if (!r) return null;
      const by = r.by || "the builder";
      if (r.kind === "reworking") return { tone: "work", code: "report_reworking", headline: "Builder reworking", next: `${r.reason} (reported by ${by}). It comes back to Ready for review when the builder hands over again.` };
      if (r.kind === "needs_decision") {
        if (r.owner === "elliot") return { tone: "need", code: "report_needs_you", headline: "Needs your decision", next: `${r.reason} (reported by ${by})` };
        if (r.owner === "chief" && r.chiefOpen === false) return { tone: "need", code: "report_nobody", headline: "A decision nobody is on", next: `${r.reason} (reported by ${by}). The chief has nothing open on this ticket, so it will not move until you or the chief take it.` };
        if (r.owner === "chief") return { tone: "wait", code: "report_with_chief", headline: "With the chief: decision", next: `${r.reason} (reported by ${by}). Nothing for you to do.` };
        return { tone: "wait", code: "report_waiting", headline: "Needs a decision", next: `${r.reason} (reported by ${by})` };
      }
      const what = r.kind === "waiting_on_pr" ? `Waiting on ${reportRefs(r)} to merge` : `Waiting on ${reportRefs(r)}`;
      return { tone: "wait", code: "report_waiting", headline: what, next: `${r.reason} (reported by ${by}). Nothing for you to do.` };
    };
    const blockedReason = (s) => (idleBlocked(s) ? `went quiet asking: ${s.comments.idleReason}` : String(s.note || "").replace(/^needs you:?\s*/i, ""));
    const blockedPr = (s) => ((String(s.note || "").match(/blocked by (?:open )?PR #(\d+)/i) || [])[1] || "");
    const blockedOnYou = (s) => blockedBase(s) && !["chief", "settled"].includes(blockedRouteOf(s));
    const blockedWithChief = (s) => blockedBase(s) && blockedRouteOf(s) === "chief";
    const blockedSettled = (s) => blockedBase(s) && blockedRouteOf(s) === "settled";
    const factoryHolding = (s) => !!(s.factory && s.factory.enabled && !["human", "escalated", "waiting"].includes(s.factory.stage) && s.comments && s.comments.hasPr);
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
    const tagClass = (s) => {
      const shown = shownStage(s);
      if (isReviewOnly(s)) return "review";
      if (shown && shown.tone === "need") return "needs";
      if (shown && shown.tone === "wait" && (reportOf(s) || waitingOf(s) || escalatedOf(s) || blockedSettled(s) || blockedWithChief(s))) return "review";
      return "";
    };
    return { regressionOf, regressionProblem, regressionBadge, reportOf, botHeldReady, checksPassedOf, tagClass, blockedReason, blockedPr, outcomeOf, MERGE_LABELS, unqueuedOf, approvedOf, liveOf, waitingInQueueOf, partialOf, postedOf, noQueueOf, readyToQueue, isMerged, isReviewOnly, agentBucket, HOLD_STAGE, BUILD_HOLD_STAGE, READY_HOLD_STAGE, QUIET_HOLD_STAGE, quietOf, stackSuffix, holdStage, chiefAskOf, escalatedOf, waitingOf, STOP_NAMES, overrideStage, shownStage, shownLane, idleBlocked, blockedBase, blockedRouteOf, blockedOnYou, blockedWithChief, blockedSettled, factoryHolding, knownPrUrl, planOf, labelOnlyOf };
  }

  root.cycleStatus = create;
  if (typeof module !== "undefined") module.exports = { create };
})(typeof window !== "undefined" ? window : globalThis);
