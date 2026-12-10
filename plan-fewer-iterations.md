# Plan: PRs with fewer comments, fewer turns, fewer common problems

Everything here is a proposal for Elliot to review. Nothing in this file has been applied.
Evidence: `retro-last-100-sessions.md` (129 sessions, every PR merged) and the retro of 50 before it. Effort and saving columns are my judgement, not measured.

## 0. Decisions (answered by Elliot)

| # | Decision |
|---|---|
| D1 | Limit is 20 files and 300 lines. The agent decides what counts as test, generated or mechanical and states the count it used in the self-assessment. The gate still blocks over the limit. Default counting: added plus deleted, excluding tests, lockfiles and generated files |
| D2 | No exemption for now. Big mechanical changes are rare, so the limit has no bypass. Revisit if one comes up. The size check runs before a PR reaches Elliot, never after |
| D3 | Run `spp-reviewer` (with `laravel-review`) and `qa-swarm` in parallel once the builder is happy with its own code, before the PR needs Elliot. Re-run only after a fix that touches logic |
| D4 | The self-assessment is a sticky PR comment, and it carries a short summary of what the reviews found and what was done about it |
| D5 | QA Swarm posts nothing on our own PRs. Its findings go into the self-assessment only |
| D6 | The Mac sleeps overnight. Cause found, see C4 below. Elliot has not chosen a fix yet |

## 1. Gates: slim, static, under a few seconds in total

Why the old ones failed: they ran PHP tests, TIA and a test container (kit commits `a32652a`, `3271d79`). CircleCI already does that. Rule: a gate reads git or the PR text and returns in about a second. If a check has to run tests it is not a gate.

| Gate | Blocks | Mechanism | Evidence |
|---|---|---|---|
| G1 Size | `ci` to `human` | `git diff --numstat` against the base, minus tests, lockfiles and generated. Over 20 files or 300 lines: refuse and require a split plan. Also check the plan JSON file list at plan time so a 45-file plan is never built | 1904 (62 files), 2223 (2183 lines), 2226 (1848), 2179 (34 files, then 7 PRs closed) |
| G2 Screenshots | hand-over | Reject "environment fault" text matching ENOENT, `not found in $PATH`, MCP, failed to connect. Required when the diff touches `.vue`, `.blade.php`, `.js`, `.css` or visible `.php`. Before and after both required for a "no visual change" claim. After the last push, each image URL returns 200 and is not a single colour. Add the Pest browser route and plain CDP Chrome to the fallback ladder | about 20 tickets, loophole reused in the same minute by two builders |
| G3 Required checks | `ci` phase | `gh pr checks` has zero failing or pending, including `codecov/patch` | 1894, 1934 |
| G4 Description truth | hand-over | PR title and body edited after the last code push. Backticked identifiers and file names in the body exist in the diff. Block "can't be reached", "not fully tested", "Screenshots pending" | about 15 tickets |
| G5 Dead code | before reviewer | `git grep` for a caller of every new method, class, factory state and branch. Anything only its own test references is deleted | 5 of 10 in one batch |
| G6 Repo rules | before commit | Jest file over 1000 lines, baseline growth, ESLint on touched `.vue`, Data snapshot tests when a Data class gains a field | 3 PRs, plus lint red after builder pushes |
| G7 No silent scripted edits | hook | Block `python ... replace` and `sed -i` on tracked files, or force a diff-stat check after | 45 of 50 transcripts, all 10 in one batch of 100 |
| G8 Blockers merged | dispatch | Do not start a builder while Linear `blockedBy` is unmerged or the ticket says "once SLM-N" | about 9 wasted sessions |

Dropped: "run each new test with the production change reverted". CI now checks that new tests fail without the code change, so neither the builder nor a gate runs it. The reviewer still judges statically whether a test could pass without the change.

## 2. The two reviewers: how they fit

What exists today:
- `spp-reviewer` runs `laravel-review` (3 passes: correctness, intent, craft; in-session under 150 changed lines, three sub-agents above) and then 10 baseline passes of its own. Read-only. Records a VERDICT in the worktree.
- `qa-swarm`: a haiku router grades blast radius, then delegates only the risky parts to sonnet or opus under 5 lenses (security, reviewer-bar, architecture, tests, frontend). Posts inline comments plus one sticky summary only if given a PR number.

What goes wrong today:
- The reviewer pass can be skipped (1562) or a blocking finding overruled on weak evidence (2148, 2049).
- It does not re-run after review fixes (2149: 5 fix-induced regressions).
- QA Swarm is not in the loop, yet when you ran it by hand it found the same Majors CodeRabbit raised after open.
- The two overlap with `spp-reviewer`'s own baseline passes, so a third reviewer would duplicate.

Proposed flow:
1. Builder finishes, G5 and G6 gates pass.
2. Once the builder is happy with its own code, in one message and in parallel: `spp-reviewer` (which keeps `laravel-review` plus only the baseline passes that are specific to your rules) and `qa-swarm` on the branch diff with no PR number. No posting.
3. Merge and dedupe findings. A finding two lenses reach independently is high confidence.
4. Builder fixes every blocking finding. It may decline one only by showing the failing behaviour at the boundary the finding names, and the decline is logged.
5. Re-run both only if a fix touched logic, a condition, a query or authorisation (not a rename, import or docblock).
6. Open the PR with the self-assessment comment already written.

Open points I have not measured, so measure before committing to this:
- Wall-clock and token cost of running both in parallel on 3 recent PRs. If it adds many minutes it repeats the slow-gates problem. Fallback: run `qa-swarm` only when the router grades the diff above low blast radius, which its design already supports.
- Whether `qa-swarm` needs its Street lens plugins available inside builder sessions (it degrades to the router plus available lenses and says so).
- `laravel-review` learns from Elliot's corrections. Builder runs must stay read-only on its files, as `spp-builder.md` already says.

## 3. Self-assessment log (PR comment)

Goal: a reviewer, a human or another agent, sees at once what was already checked and changed, and does not re-raise it. It also replaces most of the expensive retro analysis, because the data is recorded as it happens.

One sticky comment, upserted by a hidden marker like `<!-- builder-self-assessment -->` (the pattern `qa-swarm` already uses). Generated by a script from recorded facts, not written freehand, because "builder said fixed when it was not" (SLM-1798) is a known failure.

Contents:
- **Rounds table:** round, commit sha, who reviewed (spp-reviewer, laravel-review, qa-swarm, CodeRabbit, human), findings, fixed, declined with the reason.
- **What changed after self-review:** the fix commits for each fixed finding (from `git log`, not prose).
- **Checks run:** gates passed with seconds, screenshots (with URL status), test-can-fail results.
- **Summary:** three or four lines at the top: how many findings the self-review raised, how many were fixed, how many declined and why, and whether anything needs the reviewer's eye.
- **Open questions for the reviewer:** decisions the builder made that it wants confirmed, each one line.
- **Hidden JSON block:** the same data for the retro and for Cycle Control (round counts, time to merge).

Rules to keep it honest: it states only what a script verified; "reviewed" never appears without naming what ran; updated on every push that follows review feedback; skipped passes are listed as skipped.

Risks: comment noise (mitigate: one comment, edited in place), and CodeRabbit or `qa-swarm` reading it as a claim and skipping a check (mitigate: it is not a sign-off, and the wording says so).

## 4. Prompt and rule changes (builder, baseline, reviewer)

| # | Change | File |
|---|---|---|
| B1 | Never skip or overrule a blocking reviewer finding without showing the failing behaviour. Re-run the reviewer after a logic fix | `spp-builder.md` |
| B2 | Stack only when code depends on the base. Vertical slices. No pushes to an approved parent. Do not rebase a branch with an open child. Search siblings before adding a helper | `spp-builder.md` |
| B3 | Premise check: fetch one real sample of external data, grep any "bucket is public"-style claim, treat comment-purge tickets as hypotheses. Send evidence and options when a premise is false | `spp-builder.md` |
| B4 | A human reviewer's request beats a ticket design note. Chat decisions that overrule the ticket go on the ticket | `spp-builder.md` |
| B5 | Needs-you messages are self-contained with a recommendation. Never park; keep working on everything else. Ticket ids are Linear URLs | `spp-builder.md` |
| B6 | Bot findings: minimum change. Before adding a lock from a bot finding, list every writer and the lock order. Review-body nitpicks get a reply | `spp-builder.md` |
| B7 | An approval whose inline comments are all optional gets one reply and no wake-up round | `spp-builder.md` |
| B8 | Search open PRs for the same package, folder or test files before building | `spp-builder.md` |
| B9 | CI infra flake: one rerun then escalate with the log line. Red on develop: report it, never suppress, no ignore PR | `spp-builder.md` |
| B10 | Multi-PR hand-over opens with a table of PR, base, depends on, merge order | `spp-builder.md` |
| R1 | State-matrix tests for async and stateful UI; authorisation and tenancy parity; props not read once | `spp-baseline`, `spp-reviewer.md` |
| R2 | Sibling consistency: copy neighbouring guard, ordering and spelling; LLM prompts are Blade views; library-first for Spatie Data attributes | `spp-baseline` |
| R3 | Reviewer gives the single strongest replacement assertion, not options. Deleted guard means grep tests and callers | `spp-reviewer.md` |
| R4 | Queue-job and retention checklist: `retryUntil` over `tries`, no external side effect inside a transaction, do not delete rows a later step needs | `spp-baseline`, `spp-reviewer.md` |
| R5 | Cache and serialisation: anything passed to `Cache::remember` survives serialisation; moving a class lists behaviour differences (logs, guards, spelling) | `spp-baseline` |
| R6 | Perf tickets carry an Evidence field; the reviewer counts executions per request for each changed query and checks for a twin | ticket-writing, `spp-reviewer.md` |
| R7 | New secret, env var or queue dependency needs an infra and rollout line in the plan. Vendored code carries its LICENSE | `spp-baseline` |

## 5. Cycle Control (this repo)

| # | Change | Saving |
|---|---|---|
| C1 | Dispatch pre-flight: unmerged blockers, wrong repo, already built, duplicate dependency-bump PR | high: about 9 wasted sessions |
| C2 | Stop re-delivering recorded feedback; skip praise-only and no-op approvals; collapse repeat notices; re-queue gate compares to the head recorded at the last push, not local HEAD (it fired 30 times on reply-only rounds) | high: about 25 tickets of noise |
| C3 | Stacked builders must not receive the base PR's review items; compute the real cause before a "behind" nudge; stop conflict nudges while the base moves; auto-rebase children when the parent merges | high: 24 to 29 h lost on 1561 and 2148 |
| C4 | Pickup lag. Cause found: `keepawake.py` holds the Mac awake (`caffeinate -i`) only while at least one builder is running. Once the last builder is idle or waiting on review it lets go, the Mac sleeps, and the comment poller stops with it, so evening reviews wait until morning. `caffeinate -i` also does not hold a closed lid awake. Options: (a) accept it; (b) also stay awake while a PR awaits review, until an hour you set; (c) the one that works even asleep: queue an approved PR for merge when its remaining inline comments are all optional, without waiting for the builder (a PR blocked on an unreplied optional thread sat 15 to 20 h on 1551 and 1561); (d) on wake, handle approvals first. Restart prompt also carries your last open question | high: about 15 of 129 tickets |
| C5 | Feedback files never truncate a review body | medium |
| C6 | Body-only CodeRabbit findings count as comments | medium |
| C7 | Ticket freshness: fetch Linear `updatedAt` and Slack decisions before each delivery and before hand-over; on resume replay unhandled feedback | medium |
| C8 | Sibling-edit warning when another live builder touches the same files; hold and stack them instead | medium |
| C9 | Docker-hung watchdog; classify base-red CI before nudging | medium |
| C10 | Scope the `laravel-review` Stop hook so it does not fire "pushback" on a Cycle Control prompt | low |

## 6. Suggested order

1. **Today, cheap and high value:** G1 size gate with the exemption, G2 screenshot gate, G3 required checks. All static and fast. Plus D6: find out whether overnight lag is a sleeping Mac.
2. **Reviewers:** measure the parallel `spp-reviewer` plus `qa-swarm` run on 3 recent PRs, then wire it in with B1.
3. **Self-assessment comment** and its script, once the reviewer flow records structured results.
4. **Cycle Control:** C1, C2, C3, C4, together, since they share the comment and dispatch code.
5. **Prompt rules** B2 to B10 and R1 to R7 after the gates, because rules that a gate enforces can be shorter.
6. Re-run the retro after about 30 sessions to see whether rounds per PR, size and screenshots moved.
