# Retro: last 100 finished builder sessions (2 to 10 Dec 2026)

Read-only analysis. Nothing in the agent kit, repos, PRs, Linear or Slack was changed. Proposed wording is for Elliot to approve before anything is applied.

## Scope and method

The 100 most recent finished sessions in `~/.cycle-control/sessions.json` (finished 2 Dec to 10 Dec). None overlap the 50-session retro (`retro-last-50-sessions.md`).
Ten read-only analysts took 10 tickets each. Each read the PRs, every human and CodeRabbit review thread, the commits after the PR opened, `comments.json`, `journal.jsonl` and the builder transcripts (looking for Elliot's own messages).
Per-batch detail: scratchpad `retro/out1.md` to `out10.md` (about 1,160 lines).

Caveats that apply throughout:
- CI-red causes and "commits after open" are partly inferred from commit dates and transcripts, not CircleCI history.
- GitHub search was rate-limited for batches 2 and 8. PRs there were found from branch names and transcript URLs.
- Thread resolved flags were not checked (no GraphQL).
- Analysts' counts are per batch of 10 and were not independently re-verified. Treat them as "roughly this many".

## Headline

1. **Almost every top driver already has a written rule that is not enforced.** PR size, screenshots, "prove the test can fail", description truth and "don't skip a blocking reviewer finding" are all in the builder or baseline text, and each still failed repeatedly. The fix is gates and Cycle Control changes, not more prose.
2. **The costliest sessions were wasted work, not review rounds**: oversized PRs split by hand (SLM-1904, 2179, 2223, 2226), builders dispatched against unmerged blockers or the wrong repo (about 9 wasted sessions), and wrong ticket premises found late (2073, 2074, 2087, 1951, 1957).
3. **Elliot's own chat interventions were rare.** He typed nothing in the 10 sessions of batch 1, and no corrections in 8 of 10 of batch 6; batch 3 found only 4. The ones that exist all map to a missing gate (1904 split, 1951 redesign, 2032 "code dev failed fix it", 2054 re-asked after two "nothing to do" restarts, 1844/1845/1847 "half-asked questions", 1606/1619 comments left 3 days).
4. **Quiet batches show the lanes work.** The 4 mechanical Data-class tickets (1839 to 1842), the 6 tiny type cleanups in batch 7, 6 of 10 in batch 4 and 8 of 10 in batch 6 merged with no human thread or one round.

## Ranked drivers (tickets affected, from analysts' tallies)

| # | Driver | Evidence (tickets) | Already covered by a written rule? |
|---|---|---|---|
| 1 | Tests that cannot fail, or do not pin the claim | about 30 (6/10 in batches 6 and 9; 4 in batches 1, 5, 8) | Yes (baseline 3, builder step 5). Unenforced |
| 2 | Screenshots missing, after-only, or "environment fault: agent-browser ENOENT" accepted | about 20 (5/10 batch 5; 3 in batches 1, 6, 7) | Yes. Gate loophole re-used in the same minute by two builders (1554, 2107) |
| 3 | Stack and base mechanics: base rewrites, conflict nudges with a false premise, push to an approved parent, independent slices stacked | about 15, 24 to 29 h lost on 1561 and 2148 | Partly |
| 4 | PR first opened too large, then split by hand | 4 (1904 62 files, 2223 2183 lines, 2226 1848, 2179 34 files then 7 PRs closed) | Yes (20 files / 400 lines). No gate |
| 5 | Wrong or unverified premise caught only in review | 8 (2073, 2074, 2014, 2179, 2087, 1951, 1957, 1956) | Partly |
| 6 | Descriptions, titles and docs claim more than the code | about 15 (4/10 in batches 1, 9) | Yes. Unenforced |
| 7 | Dispatch while blockers unmerged, or wrong repo / already built | about 9 sessions (1561 x2, 2148, 2149, 2014, 2206, 1960 x4, 1909 x2) | Builder pre-flight works; Cycle Control ignores it |
| 8 | Cycle Control noise and mis-delivery: re-sent feedback, praise-only wake-ups, stacked sibling receiving the base PR's comments, truncated review diff | about 25 | n/a (code) |
| 9 | Review pickup lag (13 to 20 h overnight; approval-with-minors unseen 15 h on 1551) | 4 | n/a (code) |
| 10 | Lint, PHPStan, ESLint or Codecov red after the builder's own push; develop red; CI flakes | about 15 | Partly. oxfmt-only guidance misses unused imports and ESLint |
| 11 | Builder overrules or skips a blocking `spp-reviewer` finding; reviewer not re-run after fixes (2148, 1562, 2049, 2149) | 5 | Rule absent |
| 12 | Scripted edits (`python s.replace`, `sed -i`) in all 10 of batch 10 | repeat of 50-retro #2 | Yes. Still unenforced |

## Proposals: mechanical first (ordered by expected iterations saved)

### Gates (`phase.sh`, `gates.sh`, `hook.mjs`)

| # | Change | Fixes | Source |
|---|---|---|---|
| G1 | Refuse `ci` when changed files over 20 or non-test added lines over 400 (compute with `gh pr view --json` or `git diff --stat` minus tests). Refuse a merged-scope note without recounting | driver 4 | b1 #1, b2 #3, b10 #1, #12 |
| G2 | Screenshot gate: reject "environment fault" text matching `ENOENT`, `not found in $PATH`, `MCP`, `failed to connect`; require evidence when the diff touches `.vue`/`.blade.php`/`.js`/`.css`, or visible `.php`. Require before and after for any "no visual change" claim. Add the Pest `tests/Browser/*.php` `screenshot(fullPage: false)` route (proved by 2054, 2062, 1532, 1555) and plain CDP Chrome (2043, 1806) to the ladder | driver 2 | b1 #4, b2 #11, b3 P6, b5 #1 to 3, b6 P-C and P-D, b7 #11, b9 #8 |
| G3 | "Test can fail" check: for each new or changed test, run it with the production change reverted and record the result in the PR body (`test file / reverted line / result`). Replace `git stash push/pop` (shared across worktrees; 1840 popped another ticket's stash) with `git worktree`-safe revert | driver 1 | b8 #4 and #5, b1 #8 |
| G4 | Description-truth hook: on `gh pr edit --body` and `git push`, check backticked identifiers, file names, counts and "every/all/no X" sentences against the diff; block hand-over if title or body were not edited after the last code push. Block hand-over text containing "can't be reached", "not fully tested", "Screenshots pending" | driver 6 | b1 #7, b2 #7, b7 #2, b8 #7, b9 #7 |
| G5 | `gates.sh repo-rules` for the repo's own CLAUDE.md: Jest file over 1000 lines, baseline growth, `lint-composer-audit`; run ESLint on touched `.vue`; run Data snapshot tests when a Data class gains a field; run `phpstan` through the worktree compose | driver 10 | b3 P4, b1 #9, b4 #5, b5 #8 and #10 |
| G6 | Block scripted edits that no-op silently: forbid `python3 - <<EOF ... replace` and `sed -i` on tracked files in the hook, or force a `git diff --stat` check after | driver 12 | 50-retro #2, b10 |
| G7 | Re-read `reviewDecision`, `reviews`, `mergeStateStatus` and head SHA right before sending status text to Elliot | stale "needs review" claim (1908) | b9 #12 |

### `spp-builder.md`

| # | Change | Source |
|---|---|---|
| B1 | Never skip or overrule a `[blocking]` reviewer finding without showing the failing behaviour at the boundary the finding names. Re-run `spp-reviewer` after any fix that touches state logic, a condition, a query or authorisation | b3 P1 and P5, b6 P-F |
| B2 | Stacks: stack only when code depends on the base. Vertical slices, no dead-code stub in the parent. Once a PR in a stack is approved or labelled, push fixes to the next PR, not to it. Do not rebase a branch with an open child. Keep shared helpers in the parent. Search siblings for a helper before adding one | b1 #2 and #3, b5 #7, b8 #2, b10 #3 |
| B3 | Premise check: before building from a ticket, fetch one real sample of any data from another system (1951) and treat comment-purge style tickets as hypotheses (2073, 2074). When the premise is false, send the evidence and 2 to 3 options with cheap checks already run, never "can't be done" | b2 #2, b5 #6, b9 #3, b10 #2 |
| B4 | A human reviewer's requested change beats a ticket's design note; deviations from an acceptance criterion go on the ticket first. Chat decisions that overrule the ticket are recorded on the ticket | b2 #1 and #5, b8 #10 |
| B5 | Needs-you messages are self-contained: state, decision, 2 to 3 numbered options, recommendation. Do not repeat the same question in every hand-over; put it in the PR description. Every ticket id is a Linear URL | b1 #12, b10 #9 and #10 |
| B6 | Answering a bot finding: the minimum change. Review-body nitpicks count as comments and get a reply. Do not accept a suggestion that adds a startup or boot-time throw without a blast-radius check | b1 #5, b6 P-O, b10 #4, b3 P15 |
| B7 | Multi-PR hand-over opens with a table of PR, repo, base, depends on, merge order. A `Before merge:` prerequisite is also a failing-safe condition | b7 #6, b8 #14 |
| B8 | CI infra flakes: rerun policy (a red check whose log shows runner or network failure gets one rerun, then escalate with the log line). A red check that is also red on develop is reported, never suppressed, no ignore PR (2044) | b4 #3, b10 #6, b2 #6 and #8 |
| B9 | Fix two contradictory re-request rules (lines 233 and 234): do not add a review request after an approval on a later push | b9 #13 |

### `spp-baseline` and `spp-reviewer.md`

| # | Change | Source |
|---|---|---|
| R1 | State-matrix check for stateful UI and async code, and "silent failure of the new abstraction" (a test where the registration is omitted) | b3 P2, b5 #4 |
| R2 | Authorisation and tenancy parity for every endpoint and bulk action | b3 P3 |
| R3 | Reactivity: a prop, store or Inertia value that can change after mount is not read once | b4 #1 |
| R4 | Sibling consistency: copy the guard, ordering and spelling of the 20 lines either side; list the nearest two siblings' signatures for a new composable; LLM prompts are Blade views; library-first for Spatie Data attributes | b4 #4, b5 #5, b6 P-J, b7 #4, b9 #4 |
| R5 | Reviewer gives the single strongest replacement assertion, not options. Add: expected string that also appears in the fixture fails; deleted guard means grep tests and callers | b2 #10, b6 P-E and P-I |
| R6 | Queue-job and retention checklist: `retryUntil` over `tries` with `WithoutOverlapping`, no external side effect inside a DB transaction, scrub or delete jobs | b6 P-G, b8 #8 |
| R7 | Repo-skill checklist: grep the repo's `.claude/skills/*/SKILL.md` for rules on the touched file types (testing-standards, frontend, accessibility) | b9 #9, b3 P4 |
| R8 | New secret, env var, SSM key or queue dependency needs an infra and rollout line in the plan. Vendored code carries its LICENSE. No regex cleaning of data you control; hold eval rows out of prompt wording | b8 #3 and #6, b4 #6, b6 P-Q |
| R9 | CI-config tickets prove with a run and state "steady state" in the description | b2 #6, b3 P10 |

### Cycle Control code (this repo)

| # | Change | Source |
|---|---|---|
| C1 | Do not dispatch a builder while Linear `blockedBy` is unmerged, or the ticket text says "once SLM-N" or "wait for SLM-N"; pre-flight the repo and already-built work. About 9 sessions wasted | b2 #9, b3 P9, b6 P-A, b8 #1 |
| C2 | Do not re-deliver an item `comment.sh` already recorded; skip praise-only and no-op approvals; collapse repeat review-body notices; self-dismiss stale CHANGES_REQUESTED after another reviewer approves | b1 #11, b3 P14, b6 P-N, b8 #11, b9 #11 |
| C3 | Stacked builders must not receive the base PR's review items; compute the real cause before a "branch is behind" nudge on a stacked PR; stop conflict nudges while the base is moving; handle child rebases when the parent merges | b6 P-B, b9 #14, b10 #7, b3 P8 |
| C4 | Pickup latency: wake a sleeping builder on approval-with-minors immediately (highest priority); keep awake overnight; restart prompt carries Elliot's last open question | b5 #9, b6 P-P, b7 #7 |
| C5 | Review feedback files never truncate a review body (1956 judged scope from 2 of 12 files) | b9 #1 |
| C6 | Body-only CodeRabbit findings count as comments (SLM-2043's browser-check finding produced no action) | b7 #10 |
| C7 | Sibling-edit warning when another live builder's branch touches the same files; hold sibling PRs that edit the same class and stack them | b1 #6, b4 #2 |
| C8 | Docker-hung builder watchdog; base-red CI classification (2153 recorded 5 needs-you for one red check) | b10 #11, b2 #8 |
| C9 | When a PR merges within a minute of an approval with inline comments, record `skipped: merged first` and file a follow-up | b7 #8 |

## What I would do first

If you want the largest drop in rounds for the least change, do these five, in order:
1. **G2 screenshots gate**, because it is a repeat of the 50-retro and still the second biggest driver.
2. **G1 size gate** plus **B2 stack rules**: the four oversized PRs cost the most hand work.
3. **G3 and B1**: test-can-fail run, no skipping blocking findings, re-run the reviewer after fixes.
4. **C1 and C2** in Cycle Control: dispatch pre-flight and no re-delivery. They remove most of the wasted sessions and notification noise.
5. **G4 description-truth hook**.

## Not changed

No rule, gate, skill, agent or Cycle Control code was edited by this analysis. Apply nothing until Elliot approves a subset; after that, one commit per fix in `~/code/spp-agent-kit` per the `spp-retro` skill.

---

# Addendum: the 29 sessions before those 100 (27 Nov to 2 Dec)

Ranks 101 to 150 by finish time were 50 sessions. 21 of them were already in `retro-last-50-sessions.md`, so only the other 29 were analysed (batches 11 to 13, `out11.md` to `out13.md`). Together with the earlier 50-session retro, every finished session in the registry (170) is now covered.

All 29 PRs merged. Most findings repeat the 100-retro drivers, which is the useful result: the same causes appear across three weeks, so they are systemic, not a bad week.

## Confirmed repeats (counts in this 29)

| 100-retro driver | Here |
|---|---|
| 1 Tests that cannot fail | 8 of 10 (b12), 5 of 9 (b13), 3 (b11): about 16 of 29 |
| 2 and G2 Screenshots | black or dead images (SLM-1889, #2313), UI PR opened with none (SLM-1852), Elliot prompted |
| 3 Stack churn | 1907, 1903, 1933, 1932 |
| 4 Size | 1906, 1907, 1934, 1959 |
| 6 Description truth | 1835 stale title after a design change, 1877 perf claim the diff did not deliver |
| 8 and 9 Cycle Control noise and pickup lag | reviews landing in the evening, replies next morning on all 9 of b13 and on 1869/1874; "not re-queued" 39 times on 4 tickets; "you posted PR in Slack yourself" 18 times and "waiting on you" 49 times on SLM-1933 |
| 10 CI red | `codecov/patch` red at hand-over on 1894 and 1934 |

## New in this set

| # | Finding | Evidence | Where |
|---|---|---|---|
| N1 | Approved PRs with only optional or minor inline comments still cost a full round with no code change (6 of 9 in b13). Answer them all in one reply, no wake-up, and do not block re-queue on them | b12 #7, b13 P3 | `spp-builder.md`, Cycle Control |
| N2 | Re-queue gate compares the PR head to local HEAD and fired 30 times on reply-only rounds. Compare to the head recorded at the last push | b13 P2 | Cycle Control |
| N3 | Ticket redesign or a Slack decision never reached the builder (1835, 1959, 1894). Fetch Linear `updatedAt` before each feedback delivery and before hand-over, and on resume replay unhandled `spp-feedback/*.md` | b11 #1 and #12 | Cycle Control |
| N4 | Dead or unreachable code left in the diff (5 of 10 in b11). Sweep for callers of every new method, class, factory state and branch before the reviewer; delete anything only its own test references | b11 #5 | `spp-builder.md`, `gates.sh` |
| N5 | A CodeRabbit-suggested `lockForUpdate` created a deadlock (1933). Before adding a lock from a bot finding, list every writer of the same tables and their lock order | b12 #2 | `spp-builder.md` (extends B6) |
| N6 | An uncached-object blocker the tests could not see (1891): the test store did not serialise. Anything passed to `Cache::remember` and friends must survive serialisation | b12 #1 | `spp-baseline`, `gates.sh` |
| N7 | Builder writes "Elliot will decide" on questions it could check itself (1894, 1959), and SLM-1932 parked 19 h with 17 notices. Recommend, do not park, and keep working on everything else | b11 #8 and #9, b12 #4 | `spp-builder.md` (extends B5) |
| N8 | Perf tickets have no timing step. Ticket needs an Evidence field; reviewer lists executions per request for each changed query and checks for a twin the PR left alone | b12 #11, b13 P6 | ticket-writing, `spp-reviewer.md` |
| N9 | Retention and prune jobs: reviewer missed that processed rows were deleted before the failed rows that depend on them (1941) | b13 P7 | `spp-reviewer.md` (extends R6) |
| N10 | Screenshot embed check: after the last push, fetch each image URL and fail on non-200 or a single-colour image | b12 #9 | `gates.sh` (extends G2) |
| N11 | Required checks beyond CircleCI (`codecov/patch`) must be green before `ci` phase passes: `gh pr checks` has zero failing or pending | b11 #2 | `phase.sh` |
| N12 | Duplicate dependency-bump PR (1906). Before building, search open PRs for the package and for the same top-level folder or test files | b11 #10, b13 P9 | `spp-builder.md` pre-flight |
| N13 | A premise claim in a ticket ("bucket is public", "URL is signed") is grepped in code before building | b12 #3 | `spp-builder.md` (extends B3) |
| N14 | Reviewer-driven reversal: when a human request contradicts the ticket plan, check the epic's siblings and open PRs, do not park it | b11 #8 | `spp-builder.md` (extends B4) |
| N15 | The `laravel-review` Stop hook misfires in builder sessions ("Elliot's last message looks like pushback" on a Cycle Control prompt) | b11 #13 | hook config, minor |
| N16 | Before writing a test, grep for the two nearest tests that already assert the same field; a bot and a human disagreeing on one test (1953) is a decision, not a toss-up | b11 #6 | `spp-baseline` |

## Effect on the ranking

- Pickup lag (driver 9) moves up. It is now 4 tickets in the 100 plus all 9 of batch 13 and 2 in batch 12, so about 15 of 129. It looks like the poller or the Mac being down overnight (the analysts inferred this, not verified). Check whether Cycle Control and the Mac sleep overnight before building anything: keep-awake or a launchd alert may be the whole fix.
- N1 plus N2 plus the "not re-queued" notices are one Cycle Control cluster worth doing together with C2 and C4.
- Nothing here changes the five-step "what I would do first" list. It adds N1 and N2 to step 4, and N11 and N10 to the gates in steps 1 and 3.
