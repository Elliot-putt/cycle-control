# Software factory: integration plan

Branch: `software-factory`. Status: plan, nothing built yet. Elliot still approves and merges every PR.

## Goal

Today one `spp-builder` session codes, self-reviews, fixes CI and hands over. Split that into a pipeline of separate Claude sessions, one per role, each handing to the next. A single chief of staff chat is the only thing that talks to Elliot.

## Roles

| Stage | Agent | Job | Ends when |
|---|---|---|---|
| 1 Build | `spp-builder` (trimmed) | Code, tests, push, open the PR | PR open |
| 2 CI | none (Cycle Control) | Wait for CircleCI. Existing CI-fix nudging stays, sent to the builder | CI green |
| 3 Review | `spp-reviewer` (exists) | Review rounds. Findings go back to the builder, who fixes and pushes. Repeat | 2 clean rounds in a row (cap 5, then escalate) |
| 4 Intent | `spp-intent-reviewer` (new) | Reads the ticket and the repo. Does the diff do what the ticket says, nothing missing, nothing extra | verdict |
| 5 Blast radius | `spp-tripwire` (new, name suggested) | Cross-repo and blast-radius check: other repos or services that consume what changed, and any open PR or ticket that must merge first | verdict |
| 6 Security | `spp-security-reviewer` (new) | Runs the `security-reviewer` skill plus the qa-swarm security lens | verdict |
| 7 Human | none | Elliot approves and merges | merged |

A stage verdict is `pass`, `changes` (findings go back to the builder, then the pipeline resumes at the stage that failed) or `escalate` (goes to the chief of staff).

Tripwire name: other candidates were Cartographer and Shockwave. Tripwire fits best because it only speaks when something is crossed.

## Core mechanics

### Stage sessions
- A ticket keeps one worktree and one branch. Each stage is its own `claude --agent <role>` PTY with its own session id, started in that worktree. Only one stage session per ticket is alive at a time, so the worktree lock stays per worktree and is released and re-taken at each handoff.
- Registry entry per ticket gains `stages: [{role, sessionId, startedAt, endedAt, verdict, round}]` and `stage: "review"`. Persisted in the existing registry file, so restarts resume the right stage.
- `sessions.py` `Session` keeps one object per ticket; `pty` is swapped per stage. `builder_argv` takes the role's agent name instead of `team.agent`.

### Handoff
- A stage ends by running `stage.sh done <pass|changes|escalate> "<summary>"` (kit script, same pattern as `phase.sh`). It writes `spp-stage-<role>.json` and a handoff note `spp-handoff/<n>-<from>-to-<to>.md` in the git dir: what was done, what to look at, open doubts.
- Cycle Control watches for the stage file (the way it watches `spp-phase.json`), ends the finished session, then starts the next stage with a prompt built from the handoff note, the ticket and the PR. The next agent never needs the previous chat.
- `changes` resumes the builder with `--resume <builder session id>` and the findings file, as review comments do today (`commentwatch.py` already has this path).
- Gate between stages: Cycle Control, not the agent, checks the pre-conditions (PR open before review, CI green on the current head before every stage, no unresolved review threads before intent).

### CI watch (runs the whole time, not just stage 2)
Cycle Control watches CI for the PR head at every stage, through `circleci.py` and `github.py`. Stage 2 is only the first wait. A red check at any point, including after a review round pushes a fix, is flagged and handed to the right agent:

| Failure | Goes to | How |
|---|---|---|
| Infra (network, checkout, restore; the `INFRA_SIGNS` list) | nobody | Cycle Control re-runs the failed jobs, no agent woken |
| Lint, tests, types, build from the branch's code | Builder | Builder resumed with the failing job, log tail and head sha |
| Failure the builder cannot own (pipeline config, secrets, another repo's change) | Chief of staff | Escalation with the evidence |
| Same check still red after 3 builder attempts | Chief of staff, then Elliot if it cannot unblock | Escalation |

While a CI fix is in flight, the interrupted stage is paused and marked "waiting on CI fix" on the strip. The feed shows the handoff ("CI failed in lint-js, handed to Builder") and the way back. Any push changes the head, so after a CI fix the pipeline resumes at Review: earlier verdicts apply to the old diff. If CI goes red while a reviewer, intent, blast or security session is running, that session is ended and its round is not counted. Nothing moves to the human stage with a red or running check.

### Review loop
**Decided:** the reviewer is read-only. It never edits, commits or pushes; its tools are limited to reading, `gh` reads and the kit's `stage.sh`. Only the builder changes code.

Round counter in the stage record. A round is clean when the reviewer reports zero blocking and zero minor findings. Two consecutive clean rounds end the stage (the loop the self-assessment flow already runs, moved out of the builder). The existing `selfassess.py` marker comment on the PR is posted by Cycle Control from the final round record.

Each round with findings:
1. The reviewer writes its findings file and ends with verdict `changes`.
2. Cycle Control resumes the builder with the file. Trivial findings (formatting, unused imports) are batched into the same resume, never one resume per nit.
3. The builder fixes and pushes, or disputes a finding with a reason in its reply.
4. CI must be green on the new head, then the next review round starts. The reviewer rules on any dispute in that round. A dispute still open after round 2 goes to the chief of staff.

### Chief of staff
The chief of staff is the **chief of staff**: one long-lived `claude --agent spp-chief-of-staff` session, started with the app, tied to no ticket or worktree. It is the single point of contact for Elliot and an advisor to every other agent.

- **Asking it.** Any stage can ask a question, not only escalate a failure: `ask.sh "<question, what I tried, options>"` (a blocking question, the stage waits) or `escalate.sh` (something went wrong). Both append to `~/.cycle-control/factory/inbox.jsonl`. Cycle Control injects each item into the chief of staff's terminal and returns its answer to the asking session through the stage's message path.
- **Answer or pass up.** It answers from its own knowledge when it can and says why. If it can't, it raises it with Elliot, and relays his answer back. It asks Elliot only for security findings it can't dismiss, scope or product questions it has no precedent for, and anything irreversible.
- **Its own knowledge** in `~/.claude/spp/chief-of-staff/`, read fresh at every start and added to the prompt:
  - `decisions.md`: every question Elliot has answered, with the question, his answer, the reason and the date. It checks this first, so the same question never reaches him twice.
  - `rules.md`: standing policies distilled from decisions (for example "tech-debt tickets may touch X without asking").
  - `notes.md`: its own working notes: how each role tends to fail, what's in flight, context about repos and people.
  - A new decision is written the moment Elliot answers. Where an answer generalises, it adds it to `rules.md` and says so in its reply.
- **Advisor, not a gate.** It can recommend and unblock but never act outside the limits: no merging, no force push, no skipping the security stage, no approving a PR. When it overrides a stage's verdict, the override and its reason are logged to `factory-events.jsonl` and shown in the ticket feed so Elliot can reverse it.
- **Reading state.** `GET /api/factory` (every ticket, stage, round, verdict, last handoff) over `curl`. Actions: send a stage session a message, retry a stage, pause a ticket (`POST /api/factory/...`).
- **Elliot's side.** Questions for him show on the home page and fire a Mac notification, with the chief of staff's recommendation and the evidence beside the question. Elliot can also just talk to it in the chat.
- The existing `hook.mjs guard` applies to every session, the chief of staff included.

### Learnings per role
- `~/.claude/spp/learnings/<role>.md` per agent, read fresh and added to the stage prompt (the way `next-up-learnings.md` works today).
- Each agent appends with `note.sh <role> "<lesson>"` when it learns something reusable or when Elliot corrects it. Entries carry date and ticket.
- Cycle Control logs every override Elliot makes (a PR he rejects, a finding he dismisses, a chat correction) to `~/.cycle-control/factory-events.jsonl`. A later retro skill reads the learnings and the events and proposes edits to each agent's prompt. Elliot approves them. Not built in the first phases.

## UI

- Home page: new Chief of staff icon at the top of the rail that opens it. It holds the chief of staff chat (embedded terminal), the questions waiting for Elliot, and a live board of tickets by stage. The "While you were away" journal that shows on landing is replaced by this page. The Overview canvas stays.
- Ticket panel: a stage strip (Build, CI, Review r2, Intent, Blast, Security, You). The live stage is highlighted, finished stages show their verdict, and clicking one opens that session's terminal and its handoff note.
- Handoffs are explicit: an entry in the ticket feed ("Builder to Reviewer: 4 files, no open doubts"), a short flash on the strip, and each stage session carries a coloured role badge in the terminal tab. A Mac notification fires only for the human stage and for escalations, not between stages.
- Rail row shows the role and round of the live stage instead of the generic phase.

## Concurrency and limits
- `MAX_LIVE_BUILDERS` counts stage sessions. A ticket waiting on CI holds no session. Review-stage sessions use the existing review slot (`slot_free(review=True)`).
- Several tickets run different stages at once; one ticket runs one stage at a time.

## Rollout
Behind `FACTORY=true` (default off). With it off, behaviour is unchanged. Per ticket opt-in first, so existing builders mid-build are untouched.

1. Phase 1, pipeline skeleton: stage records, `stage.sh`, handoff notes, role-aware start and resume, stage strip in the UI. Build then Review with the loop. Tests.
2. Phase 2, intent, blast radius and security agents added to the pipeline; agent files in `~/code/spp-agent-kit`.
3. Phase 3, chief of staff: session, knowledge files, `ask.sh`, inbox, `/api/factory`, home page, notifications.
4. Phase 4, learnings files and events log; later the retro skill.
5. Trim `spp-builder.md` once the reviewer loop lives outside it.

## Decided
- Reviewer is read-only; the builder fixes.
- Review loop ends after 2 clean rounds in a row; after 5 rounds without that, escalate to the chief of staff.
- Tripwire reads other repos' open PRs through `gh` and Linear tickets not yet in a PR, read-only.

## Open questions
- Should the security stage run before intent? Planned order puts it last so cheap checks fail first.
- Home page: the landing page is the "While you were away" journal (`renderJournal` in `app.js`), shown only when no ticket is selected, with no way back to it. Planned: the new home page replaces it, with the chief of staff chat and waiting questions on top and the stage board below. Open: drop the journal entirely, or keep it as a collapsed "Activity" section at the bottom of home.

## Not changing
- PR approval and merge stay with Elliot. Next up and its picker are untouched. Auto-start on free slots stays a later step.
