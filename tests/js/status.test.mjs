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

test("a quiet builder the chief is on is not yet your problem", () => {
  const s = session({
    outcome: "waiting",
    comments: { hasPr: true, quietSay: "PR 30 is current", blockedRoute: "chief" },
    factory: { enabled: true, stage: "build", awaitingFix: false, queued: false },
  });
  const st = status();
  assert.notEqual(st.agentBucket(s), "needs");
  assert.equal(st.shownStage(s).headline, "With the chief: builder stopped");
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

const livePr = (n, extra = {}) => ({ url: `https://github.com/o/r/pull/${n}`, open: true, merged: false, owner: "", draft: false, ci: "SUCCESS", approved: false, labels: [], ...extra });

test("only held bot comments with green CI do not stop a PR being ready for review", () => {
  const s = session({
    outcome: "waiting",
    prUrl: "https://github.com/o/r/pull/1",
    comments: { hasPr: true, roundsPaused: true, waiting: 1, needsYou: 0, prs: [livePr(1), livePr(2)], stage: { tone: "wait", headline: "1 bot comment held, not sent to the builder" }, status: { open: true, ci: "SUCCESS", labels: [] } },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "review");
  assert.equal(st.shownStage(s).headline, "Ready for your approval");
  assert.match(st.shownStage(s).next, /1 bot comment is held/);
});

test("held bot comments with CI still red are not a reason to ask you: the builder is on the CI", () => {
  const s = session({
    outcome: "waiting",
    prUrl: "https://github.com/o/r/pull/1",
    comments: { hasPr: true, roundsPaused: true, waiting: 1, needsYou: 0, prs: [livePr(1, { ci: "FAILURE" })], stage: { tone: "wait", headline: "held" }, status: { open: true, ci: "FAILURE", labels: [] } },
  });
  assert.equal(status().agentBucket(s), "working");
});

test("held bot comments never hide a human review comment that needs you", () => {
  const s = session({
    outcome: "waiting",
    prUrl: "https://github.com/o/r/pull/1",
    comments: { hasPr: true, roundsPaused: true, waiting: 1, needsYou: 1, prs: [livePr(1)], status: { open: true, ci: "SUCCESS", labels: [] } },
  });
  assert.equal(status().agentBucket(s), "needs");
});

test("bot comments the builder is picking up do not stop a PR being ready to approve", () => {
  const s = session({
    outcome: "working",
    comments: { waiting: 3, waitingHuman: 0, prs: [livePr(1)], stage: { tone: "work", headline: "Builder is working through 3 review comments" } },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "review");
  assert.equal(st.shownStage(s).headline, "Ready for your approval");
  assert.match(st.shownStage(s).next, /3 bot comments are open/);
  assert.equal(st.planOf(s).mode, "both");
});

test("a person's comment waiting for the builder still means the ticket is working", () => {
  const s = session({
    outcome: "working",
    comments: { waiting: 2, waitingHuman: 1, prs: [livePr(1)], stage: { tone: "work", headline: "Builder is working through 2 review comments" } },
  });
  assert.equal(status().agentBucket(s), "working");
});

test("bot comments do not make the factory's own checks look finished", () => {
  const s = session({
    outcome: "working",
    comments: { waiting: 2, waitingHuman: 0, prs: [livePr(1)] },
    factory: { enabled: true, stage: "review", awaitingFix: false, queued: false },
  });
  assert.equal(status().agentBucket(s), "working");
});

const factoryDone = { enabled: true, stage: "human", awaitingFix: false, queued: false, prs: { done: 1, total: 1 } };

test("a ticket back in work after its checks passed says why, so it is not mistaken for a new build", () => {
  const s = session({
    outcome: "working",
    factory: factoryDone,
    comments: { waiting: 2, waitingHuman: 0, prs: [livePr(1, { ci: "PENDING" })], status: { open: true, ci: "PENDING", labels: [] }, stage: { tone: "work", headline: "CI is running", next: "Waiting for the checks to finish." } },
  });
  const st = status();
  assert.equal(st.agentBucket(s), "working");
  const stage = st.shownStage(s);
  assert.equal(stage.headline, "Checks passed earlier · CI is running");
  assert.match(stage.next, /already passed/);
  assert.match(stage.next, /2 bot comments are also being fixed/);
  assert.match(stage.next, /You can approve now/);
});

test("the after-checks wording is for finished tickets only, never for one still being built or checked", () => {
  const building = session({
    outcome: "working",
    factory: { enabled: true, stage: "review", prs: { done: 0, total: 1 } },
    comments: { waiting: 0, stage: { tone: "work", headline: "CI is running", next: "" } },
  });
  assert.doesNotMatch(status().shownStage(building).headline, /Checks passed/);
  const plain = session({ outcome: "working", comments: { waiting: 0, stage: { tone: "work", headline: "CI is running", next: "" } } });
  assert.equal(status().shownStage(plain).headline, "CI is running");
});

test("a chief-owned decision the chief has nothing open on is not shown as with the chief", () => {
  const s = session({
    outcome: "sleeping",
    report: { kind: "needs_decision", owner: "chief", reason: "size exception keyed to the wrong worktree", by: "builder", chiefOpen: false },
    comments: noPr,
  });
  const st = status();
  assert.equal(st.agentBucket(s), "needs");
  assert.equal(st.shownStage(s).headline, "A decision nobody is on");
  const held = session({ report: { kind: "needs_decision", owner: "chief", reason: "x", by: "builder", chiefOpen: true }, comments: noPr });
  assert.equal(st.shownStage(held).headline, "With the chief: decision");
  assert.equal(st.agentBucket(held), "parked");
});

test("a builder the chief says is reworking is working, not with the chief", () => {
  const s = session({
    outcome: "working",
    report: { kind: "reworking", owner: "nobody", reason: "Elliot asked for a Laravel policy instead of abort in the controller", by: "chief-of-staff" },
    comments: noPr,
  });
  const st = status();
  assert.equal(st.agentBucket(s), "working");
  assert.equal(st.shownStage(s).headline, "Builder reworking");
  assert.match(st.shownStage(s).next, /Laravel policy/);
});

function regression(kind, state, extra = {}) {
  return {
    state,
    kind,
    headline: "Regression check failed",
    reason: "The regression check failed after the merge.",
    links: [
      { label: "CircleCI job", url: "https://circleci.com/job/1" },
      { label: "PR", url: PR },
      { label: "PR comments", url: PR + "#issue-comment-box" },
    ],
    ...extra,
  };
}

const mergedSession = (reg) =>
  session({
    outcome: "finished",
    finished: true,
    regression: reg,
    comments: { status: { open: false, merged: true, labels: [], blocking: [] }, prs: [{ url: PR, open: false, merged: true }] },
  });

test("a merged ticket waiting on its regression check keeps a quiet badge and stays in Done", () => {
  const st = status();
  for (const state of ["deploying", "awaiting"]) {
    const s = mergedSession(regression("awaiting", state));
    assert.equal(st.regressionBadge(s).text, "Awaiting regression check");
    assert.equal(st.regressionProblem(s), false);
    assert.notEqual(st.agentBucket(s), "needs");
  }
});

test("passed and skipped regression checks show a badge and never reach Needs you", () => {
  const st = status();
  assert.equal(st.regressionBadge(mergedSession(regression("passed", "passed"))).text, "Regression passed");
  for (const state of ["skipped", "skipped_no_code"]) {
    const s = mergedSession(regression("quiet", state));
    assert.equal(st.regressionBadge(s).text, "Regression skipped");
    assert.notEqual(st.agentBucket(s), "needs");
    assert.equal(st.regressionProblem(s), false);
  }
});

test("a regression problem pulls the merged ticket out of Done into Needs you with a reason and links", () => {
  const st = status();
  for (const state of ["failed", "could_not_test", "no_verdict", "pipeline_failed"]) {
    const s = mergedSession(regression("problem", state));
    assert.equal(st.regressionProblem(s), true);
    assert.equal(st.agentBucket(s), "needs");
    assert.equal(st.regressionBadge(s), null);
    const stage = st.shownStage(s);
    assert.equal(stage.tone, "need");
    assert.match(stage.next, /failed after the merge/);
    assert.match(stage.next, /circleci\.com\/job\/1/);
    assert.match(stage.next, /issue-comment-box/);
  }
});

test("a ticket with no regression result behaves as before", () => {
  const st = status();
  const s = mergedSession(null);
  assert.equal(st.regressionBadge(s), null);
  assert.equal(st.regressionProblem(s), false);
  assert.equal(st.agentBucket(s), "parked");
});
