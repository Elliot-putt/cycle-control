import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { create } = require("../../src/cyclecontrol/ui/assets/status.js");

const PR = "https://github.com/o/r/pull/1";

function session(overrides = {}) {
  const { comments = {}, factory, ...rest } = overrides;
  return {
    id: "SLM-1",
    outcome: "sleeping",
    phase: "human",
    prUrl: PR,
    approved: false,
    slackLink: "",
    slackLinks: {},
    attention: "",
    factory: factory || { enabled: false },
    comments: {
      hasPr: true,
      repoUrl: "https://github.com/o/r",
      prNumber: 1,
      needsYou: 0,
      waiting: 0,
      items: [],
      status: { open: true, merged: false, approved: false, ci: "SUCCESS", conflicting: false, labels: [], blocking: [] },
      prs: [{ url: PR, open: true, merged: false, owner: "", draft: false, approved: false, labels: [] }],
      stage: { tone: "review", headline: "Ready for your review", next: "" },
      ...comments,
    },
    ...rest,
  };
}

const status = (questions = []) => create(() => ({ factory: { questions } }));

test("a PR nobody has reviewed is ready for the human", () => {
  const s = session();
  assert.equal(status().agentBucket(s), "review");
  assert.equal(status().shownStage(s).headline, "Ready for your review");
});

test("a re-review wait you have not posted needs your approval", () => {
  const s = session({
    comments: {
      status: { open: true, merged: false, approved: false, ci: "SUCCESS", labels: [], blocking: ["EMChadwick"] },
      stage: { tone: "wait", code: "awaiting_re_review", reviewers: ["EMChadwick"], headline: "Awaiting re-review by @EMChadwick", next: "" },
    },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "review");
  assert.equal(st.shownStage(s).headline, "Ready for your approval");
  const plan = st.planOf(s);
  assert.equal(plan.mode, "both");
  assert.match(plan.title, /Ready for your approval/);
  assert.match(plan.button, /^Approve: add mergequeue and post to Slack/);
});

test("the same re-review wait is parked once you have posted it", () => {
  const s = session({
    slackLink: "https://slack/x",
    slackLinks: { [PR]: "https://slack/x" },
    comments: {
      status: { open: true, merged: false, approved: false, ci: "SUCCESS", labels: [], blocking: ["EMChadwick"] },
      stage: { tone: "wait", code: "awaiting_re_review", reviewers: ["EMChadwick"], headline: "Awaiting re-review by @EMChadwick", next: "" },
    },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "parked");
  assert.equal(st.shownStage(s).headline, "Awaiting re-review by @EMChadwick");
});

test("factory checks running keep a ticket under working, with the stack position", () => {
  const s = session({
    outcome: "waiting",
    factory: { enabled: true, stage: "review", round: 2, clean: 0, cleanNeeded: 2, prs: { done: 1, total: 3 } },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "working");
  assert.equal(st.shownStage(s).headline, "Factory checks running (PR 2 of 3)");
});

test("the next PR of a stack waiting for CI is not a stopped builder", () => {
  const s = session({
    outcome: "waiting",
    comments: { quietSay: "Builder idle" },
    factory: { enabled: true, stage: "build", awaitingFix: false, queued: true, prs: { done: 1, total: 2 } },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "working");
  assert.equal(st.shownStage(s).headline, "Next PR waits for its CI (PR 2 of 2)");
});

test("a quiet builder before hand-over needs you", () => {
  const s = session({
    outcome: "waiting",
    comments: { quietSay: "I stopped to ask which table" },
    factory: { enabled: true, stage: "build", awaitingFix: false, queued: false },
  });
  assert.equal(status().agentBucket(s), "needs");
});

test("a ticket with the chief is parked and says which decision", () => {
  const s = session({
    factory: { enabled: true, stage: "escalated", stoppedOn: "blast", reason: "twice blocking" },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "parked");
  assert.equal(st.shownStage(s).headline, "With the chief: Tripwire decision");
});

test("an open chief question for you moves the ticket to needs you", () => {
  const s = session({
    factory: { enabled: true, stage: "escalated", stoppedOn: "security", reason: "x" },
  });
  const st = status([{ id: "q1", text: "SLM-1 asks whether to accept the risk" }]);
  assert.equal(st.agentBucket(s), "needs");
  assert.equal(st.shownStage(s).headline, "Waiting for your answer in Chief");
});

test("a ticket waiting on another PR is parked with the PR number", () => {
  const s = session({
    factory: { enabled: true, stage: "waiting", waitingOn: ["2843"], waitingRole: "blast", reason: "collides" },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "parked");
  assert.equal(st.shownStage(s).headline, "Waiting on #2843 to merge");
});

test("approved and queued tickets are parked and show the queue plan", () => {
  const s = session({
    approved: true,
    comments: {
      status: { open: true, merged: false, approved: true, ci: "SUCCESS", labels: ["mergequeue"], blocking: [] },
      prs: [{ url: PR, open: true, merged: false, owner: "", draft: false, approved: true, labels: ["mergequeue"] }],
    },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "parked");
  assert.equal(st.planOf(s).mode, "wait");
});

test("a builder that failed needs you whatever else is true", () => {
  const s = session({ outcome: "failed" });
  assert.equal(status().agentBucket(s), "needs");
});

test("a stage flagged for attention, such as a trust prompt, needs you", () => {
  const s = session({ outcome: "waiting", attention: "Waiting for you to trust the folder /x", factory: { enabled: true, stage: "review" } });
  assert.equal(status().agentBucket(s), "needs");
});

test("a repo with no merge queue only posts to Slack", () => {
  const s = session({ comments: { noQueue: true } });
  const plan = status().planOf(s);
  assert.equal(plan.mode, "slack");
  assert.equal(plan.button, "Post to Slack");
});

test("a new PR after approval is called out", () => {
  const second = "https://github.com/o/r/pull/2";
  const s = session({
    approved: true,
    comments: {
      status: { open: true, merged: false, approved: false, ci: "SUCCESS", labels: ["mergequeue"], blocking: [] },
      prs: [
        { url: PR, open: true, merged: false, owner: "", draft: false, approved: true, labels: ["mergequeue"] },
        { url: second, open: true, merged: false, owner: "", draft: false, approved: false, labels: [] },
      ],
    },
  });
  assert.match(status().planOf(s).title, /New PRs came in after you approved/);
});

test("a builder blocked on someone else's PR is not ready for review, even if its chat mentions that PR", () => {
  const s = session({
    outcome: "waiting",
    prUrl: "https://github.com/o/r/pull/1856",
    note: "needs you: SLM-1 blocked by open PR #1856",
    comments: { hasPr: false, status: null, stage: null, prs: [], blockedRoute: "settled" },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "parked");
  assert.equal(st.blockedSettled(s), true);
});

test("a re-review wait is recognised by its code, not by its wording", () => {
  const s = session({
    comments: {
      status: { open: true, merged: false, approved: false, ci: "SUCCESS", labels: [], blocking: ["A", "B"] },
      stage: { tone: "wait", code: "awaiting_re_review", reviewers: ["A", "B"], headline: "Something else entirely", next: "" },
    },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "review");
  assert.match(st.shownStage(s).next, /@A, @B still has to re-review/);
});

test("changes requested by a reviewer after an approval is not treated as a re-review wait", () => {
  const s = session({
    comments: {
      stage: { tone: "wait", code: "changes_requested", reviewers: ["A"], headline: "Awaiting re-review by @A", next: "" },
    },
  });
  assert.equal(status().shownStage(s).headline, "Awaiting re-review by @A");
});

test("merge conflicts on a PR under factory checks show the conflict, not the checks", () => {
  const s = session({
    outcome: "waiting",
    factory: { enabled: true, stage: "review" },
    comments: { stage: { tone: "work", code: "merge_conflicts", headline: "Anything", next: "" } },
  });
  assert.equal(status().shownStage(s).code, "merge_conflicts");
});

test("a ticket settled by the chief as blocked on another PR is labelled like any other wait on a PR", () => {
  const s = session({
    outcome: "waiting",
    prUrl: "https://github.com/o/r/pull/1856",
    note: "needs you: SLM-1 blocked by open PR #1856 (not on develop)",
    comments: { hasPr: false, status: null, stage: null, prs: [], blockedRoute: "settled" },
  });
  const st = status();
  assert.equal(st.shownStage(s).headline, "Waiting on #1856 to merge");
  assert.equal(st.tagClass(s), "review");
});

test("the tag of a ticket waiting on a PR matches the tag of one waiting on the chief", () => {
  const waiting = session({ factory: { enabled: true, stage: "waiting", waitingOn: ["9"], waitingRole: "blast", reason: "x" } });
  const chief = session({ factory: { enabled: true, stage: "escalated", stoppedOn: "blast", reason: "x" } });
  const st = status();
  assert.equal(st.tagClass(waiting), st.tagClass(chief));
});

const noPr = { hasPr: false, status: null, stage: null, prs: [] };

test("a reported wait on a PR needs no guessing from the note", () => {
  const s = session({
    outcome: "waiting",
    note: "something the builder typed that says nothing useful",
    report: { kind: "waiting_on_pr", waitingOn: ["#1856"], owner: "nobody", reason: "needs useDataTableNavigation", by: "chief-of-staff" },
    comments: noPr,
  });
  const st = status();
  assert.equal(st.agentBucket(s), "parked");
  assert.equal(st.shownStage(s).headline, "Waiting on #1856 to merge");
  assert.match(st.shownStage(s).next, /reported by chief-of-staff/);
  assert.equal(st.tagClass(s), "review");
});

test("a reported PR link shows as its number", () => {
  const s = session({
    report: { kind: "waiting_on_pr", waitingOn: ["https://github.com/o/r/pull/12", "#3"], owner: "nobody", reason: "x", by: "builder" },
    comments: noPr,
  });
  assert.equal(status().shownStage(s).headline, "Waiting on #12, #3 to merge");
});

test("a reported wait on a ticket names the ticket", () => {
  const s = session({ report: { kind: "waiting_on_ticket", waitingOn: ["SLM-2000"], owner: "nobody", reason: "x", by: "builder" }, comments: noPr });
  assert.equal(status().shownStage(s).headline, "Waiting on SLM-2000");
});

test("a decision reported for Elliot needs you, one for the chief is parked", () => {
  const mine = session({ outcome: "waiting", report: { kind: "needs_decision", owner: "elliot", reason: "which table?", by: "builder" }, comments: noPr });
  const theirs = session({ outcome: "waiting", report: { kind: "needs_decision", owner: "chief", reason: "which table?", by: "builder" }, comments: noPr });
  const st = status();
  assert.equal(st.agentBucket(mine), "needs");
  assert.equal(st.shownStage(mine).headline, "Needs your decision");
  assert.equal(st.tagClass(mine), "needs");
  assert.equal(st.agentBucket(theirs), "parked");
  assert.equal(st.shownStage(theirs).headline, "With the chief: decision");
});

test("a report never hides review comments that need you", () => {
  const s = session({
    report: { kind: "waiting_on_pr", waitingOn: ["#5"], owner: "nobody", reason: "x", by: "builder" },
    comments: { needsYou: 2 },
  });
  assert.equal(status().agentBucket(s), "needs");
});

test("a ticket with no report still falls back to what it did before", () => {
  const s = session({ outcome: "waiting", note: "needs you: SLM-1 blocked by open PR #77", comments: { ...noPr, blockedRoute: "settled" } });
  assert.equal(status().shownStage(s).headline, "Waiting on #77 to merge");
});
