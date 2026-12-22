# Working on Cycle Control (read this first)

Cycle Control is Elliot's desktop dashboard and "software factory" for Linear tickets. It runs on his Mac at http://127.0.0.1:8770, starts one Claude Code builder per ticket in its own git worktree, and pipes each PR through Build, CI, Review, Intent, Tripwire, Security and finally Elliot. Python (aiohttp) backend, vanilla JS front end, no build step. Elliot approves and merges every PR himself.

You may be a different AI from the one that built this, with none of its memory. Everything you need is here. When something here disagrees with the code, the code wins; fix this file.

## Hard rules

1. Never write code comments of any kind. Docblocks (a docstring directly under a `def` or `class`) are the only allowed prose. CI rejects comments.
2. Never push this repo unless Elliot says so. If he does, push only to `Elliot-putt/cycle-control` with his personal GitHub account.
3. Never merge a PR, approve one, force push, add the `mergequeue` label, or skip a security stage on Elliot's behalf. The one exception is Elliot's own rule below ("Later checks"): Cycle skips security only when the diff touches no sensitive path.
4. Never touch the `spectre_insights` database.
5. Tests must never write to `~/.cycle-control` or call Slack. Use `tmp_path` and fakes.
6. Never print, commit or paste the Slack token or the Linear key (both live in `.env`, mode 600). If you see one in a transcript, tell Elliot to rotate it.
7. Commit only when asked. Stage by explicit path, never `git add -A`. End commit messages with the co-author line your own harness requires, if any.
8. On macOS `sed -i` needs `-i ''`. A failed `sed && python3` silently skips the python, so run them separately.

## Run, test, restart

```bash
cd ~/code/cycle-control
uv run pytest -q                       # all tests, about 20 seconds (includes the node tests for status.js)
uv run ruff format -q src tests        # then:
uv run ruff check src tests -q         # both must be clean before a commit
launchctl kickstart -k gui/$(id -u)/com.cyclecontrol.app    # restart the real app
```

- The real app is a launchd service, `com.cyclecontrol.app`. Restart it only with the `launchctl kickstart -k` line above. Never `kill` it, never run a second copy on port 8770.
- A restart ends every builder terminal. Builders resume themselves from their saved conversation ids. Restarting is fine when you changed Python; wait about 8 seconds, then `curl -s -o /dev/null -w "%{http_code}" localhost:8770/` should print 200.
- JS, CSS and HTML under `src/cyclecontrol/ui/assets/` are served live: reload the window, no restart.
- Logs: `~/.cycle-control/cycle-control.log`. State: `~/.cycle-control/sessions.json` (one entry per ticket, includes `builderSessionId` and `workPath`), `comments.json`, `journal.jsonl`, `factory/` (chief inbox, outbox, questions).
- Config: `.env` (see `.env.example`) and `teams.json` (Linear team key to repo, GitHub repo, agent, base branch, worktree prefix). SLM tickets map to `~/code/slm-<number>` in `street-partner-platform`; Street (CRM) tickets are really worked in `~/code/street-*` or `~/code/street/.claude/worktrees/...`. See "Two repos" below.

## Map of the code (`src/cyclecontrol/`)

| File | Job |
| --- | --- |
| `server.py` | All HTTP routes (the list is at the bottom of `build_app`), approve and Slack post, nuke |
| `sessions.py` | `Session` and the session manager: start, resume, sleep, wake, stage start, saved state |
| `factory.py` | The pipeline state machine and the reviewer prompts. `tick()` runs on a timer |
| `commentwatch.py` | Polls PR review threads and CI, nudges builders, routes things to the chief, requeue and dismiss scripts |
| `chief.py` | The chief-of-staff session, its inbox, outbox and questions |
| `comments.py` | Review comment store and the view the UI shows |
| `github.py`, `linear.py`, `slack.py`, `circleci.py` | External APIs. `slack.py` uses the Web API when a token is set |
| `activity.py`, `sessionlog.py` | Reading Claude transcripts. `builder_transcript` finds the builder's conversation |
| `workpath.py` | Finds the checkout a PR really lives in (see below) |
| `nuke.py`, `stackctl.py`, `memwatch.py`, `locks.py` | Tearing a ticket down, Docker stacks per worktree, memory pressure, one builder per worktree |
| `nextup.py`, `autopickup.py` | The Next up drawer and (disabled) auto-start |
| `ui/assets/status.js` | Every rule that decides what a ticket is: its bucket (Needs you, Ready for review, Working, Parked), its headline, and the Approve box (`planOf`). Pure functions of a session object, no DOM. Tests: `tests/js/status.test.mjs` |
| `ui/assets/app.js` | The rest of the front end: rendering, clicks, terminals. It gets the status functions from `window.cycleStatus` |

Tests are in `tests/`, one file per area, using small fakes. Copy the nearest existing test when you add one. When you add a field to `Session`, add it to the fake sessions in the tests that serialise sessions.

## The factory in one paragraph

With `FACTORY=true`, a builder (`spp-builder`) opens a PR and gets CI green. The app then ends the builder and starts a read-only reviewer session in the same worktree. Findings go back to the builder, which is resumed in its own conversation, fixes and waits for CI; two clean review rounds in a row finish review (five rounds stops the ticket). Then Intent, Tripwire (blast radius) and Security run. A single long-lived chief-of-staff session (`spp-chief-of-staff`) answers questions from `~/.claude/spp/chief-of-staff/{rules,decisions,notes}.md` and only brings Elliot what it cannot settle. A PR approved and queued by a human before the factory finishes is normal; the banner then says the builder is addressing review comments.

### Decisions about the factory (Elliot, 2026-12-17)

- **Later checks are trimmed and capped** (`factory.py`, `FactoryState`). Intent, blast radius (Tripwire) and security each run at most `MAX_STAGE_RUNS` (2) times per PR; a second blocking finding goes to the chief. Minor-only `changes` from those three count as a pass: the notes go to `state.advisories` and into the hand-over comment, and the builder is not woken. Three minor-only review rounds in a row (`MAX_MINOR_LOOPS`) go to the chief.
- **Skip rules** (`_skip_reason`): blast radius is skipped when every changed file is a test, doc, CI or lint-config file (`non_runtime_only`); intent and blast are skipped for `size/XS` PRs; security runs only when a changed path concerns auth, uploads, personal data, permissions, config, routes or dependencies (`touches_sensitive`). The file list comes from `github.pr_files_by_url`. A skip is logged as a `skipped` event and shown in the hand-over comment.
- **Every PR of a stack goes through the checks, one after another.** `pick_pr` takes the first live, non-draft PR not in `state.prs_done`; `_status` reads that PR's own CI, head and labels from the view's `prs` list. When a PR passes (or skips) every check, `_finish_pr` records it in `prs_done`, posts its own `handover-<number>` comment on it, and moves the ticket back to `build` for the next PR (the card says "Next PR waits for its CI"); only when none is left does the ticket go to `human`. Caps, minor loops, advisories and `pr_round` restart for each PR (`_reset_for_new_pr`); `round` keeps counting so stage resume ids stay unique. A PR that joins after `human` re-opens the ticket (`_pick_up_new_pr`); a ticket already at `human` with no `prs_done` adopts its current PRs as done. Stage sessions are not parallel within a ticket: a ticket has one terminal that the builder and each stage share, so PRs go in turn while different tickets run side by side. Reviewer prompts carry a stack note telling them to read their PR with `gh pr diff`. A `waits-on:` naming another PR of the same stack is ignored.
- **`waiting` stage.** A later check that writes `waits-on: #<pr> <why>` (and no `blocking:` line) puts the ticket in the `waiting` stage instead of waking the builder. The chief gets an `fyi` item, the card says "Waiting on #<pr> to merge", and `_resume_if_unblocked` retries it at review once those PRs merge or close. The Tripwire agent is told to use `waits-on:` for anything the PR's author cannot fix.
- **A builder that stops before handing over goes to the chief.** A builder quiet for 15 minutes (`IDLE_ROUTE_SECONDS`) mid-task is routed to the chief by `_route_idle` whether or not it has a PR (`_stall_say`: no PR of its own, or a PR it has not handed over). The chief settles it with `answer.sh` (which wakes the builder) or takes it to Elliot. While the chief has it the card says "With the chief: builder stopped" and is not under Needs you; once escalated or if no route exists it says "Builder stopped: see its note" under Needs you.
- **Elliot is grabbed by every chief question.** The chief's notifier is `alert` (a desktop popup), not `notify` (journal only, which is why a question about SLM-2232 went unseen). A question still open is raised again every `REMIND_SECONDS` (30 minutes) by `ChiefOfStaff._remind`, checked once a minute; a restart starts the timers fresh. The chief agent (rule 2i) raises a prerequisite PR of a stack with full links and the merge order as soon as the earlier PR is ready.
- **The Claude review app's inline threads are feedback.** The `claude` GitHub bot reviews Street PRs with inline threads (red findings and optional yellow ones). `comments._skip_bot` used to drop every bot but CodeRabbit, so those threads were invisible: builders never saw them and the chief was never asked. Inline threads from `REVIEW_BOTS` are now ingested like CodeRabbit's and count as bot feedback (`is_bot_login`), so the three-round cap applies. Its summary comments and review bodies are still skipped. Internal checks and PR comments are separate: once the factory's checks are done and CI is green, bot comments (CodeRabbit, Claude) still open or being picked up never stop a ticket being Ready for review and approvable (`botHeldReady` in `status.js`, from `waitingHuman` in the comments view); the builder fixes them in the background as new commits. A person's waiting comment still keeps the ticket Working. Commits made to fix PR comments after the checks passed are not re-run through the internal review. A ticket whose factory stage is `human` but is back in Working (comment fixes, CI re-running, CI red on new commits) says so: its headline starts "Checks passed earlier · " (`afterChecksStage` in `status.js`) and the text explains that the factory's own checks already passed and the ticket returns to Ready for review once CI is green. Held bot comments no longer put a ticket under Needs you.
- **A stale request for changes is dismissed by Cycle, then by the builder.** `_auto_dismiss` (runs `dismiss.sh` from the checkout, once per head) and `_nudge_dismiss` (tells the builder) fire when `state.approvers` and `state.blocking` are both set, CI is green and no thread is open. They used to test `state.approved`, which is false whenever anyone blocks, so they never fired. `dismiss.sh` (kit) also accepts a request for changes that has only a review body once the builder posted a marked reply after it (`comment.sh r:<id> replied`). The chief agent has rule 2j for this.
- **A report must be true.** `needs_decision` owned by the chief is only shown as "With the chief: decision" while the chief has something open on the ticket (`ChiefOfStaff.has_open_item`: an unanswered inbox item that names the ticket, or an open question to Elliot); the state sends this as `report.chiefOpen`. When it has nothing, the card says "A decision nobody is on" under Needs you. A builder sent back to change something is reported with kind `reworking` (board: Working, "Builder reworking"); `sweep_reports` clears it when the builder writes phase `human` again after the report (`Progress.phase_at`). Chief rule 2k and the builder file tell them which to use.
- **A size exception reaches a Street worktree before any PR exists.** `workpath.locate` needs a PR to find the checkout, so a builder working in a sibling repo's worktree before opening one had its exception written only to the team worktree and the gate kept blocking (SLM-2665). `Factory.find_checkout_before_pr` (called when an exception is granted) looks for a worktree on a branch named for the ticket (`workpath.locate_by_ticket`), stores it as `work_path`, and `write_everywhere` then writes the file there too.
- **The app only answers this Mac's own pages.** `local_requests_only` (first middleware in `server.py`) refuses a request whose Host is not localhost/127.0.0.1, whose Origin is not the app's own, or whose `Sec-Fetch-Site` is cross-site; the signed GitHub webhook path is exempt. Without it any web page open in the browser could POST a text/plain JSON body (no preflight) to this app and approve, nuke, answer chief questions or type into builders running with permissions skipped. Scripts use `curl` to `127.0.0.1` and send no Origin, so they are unaffected.
- **Pause and the usage limit.** `PauseGate` (`pause.py`, state kept in `prefs.json`) is the one switch for starting new work. The Pause button (`POST /api/pause`) and Claude's own usage-limit screen both set it. While paused Cycle skips `factory.tick`, the comment polls and deliveries, auto-pickup and `POST /api/factory/start` (409); live sessions, saved state, the chief and manual Start from the UI carry on. `_scan_usage_limit` (watch loop) looks at the end of each idle terminal for a limit phrase plus a reset time (`pause.find_limit`; the exact wording is not confirmed, so it needs both, to avoid matching code or chat that mentions limits), pauses until the reset plus 90 seconds (30 minutes when the time cannot be read) and raises one alert; `_carry_on_after_limit` then sends each session still sitting at that screen the usual carry-on note once.
- **Housekeeping.** The hourly `housekeeping_step` cuts `journal.jsonl` to its newest 2000 lines above 4 MB and trims `launchd.log` above 20 MB to a 1 MB tail (`launchd.log.1`). The polled state clips comment bodies of finished tickets to 400 characters. `CIRCLECI_TOKEN` is read from the environment, else from `env` in `~/.claude/settings.json` (`circleci.find_token`), so CircleCI reads and re-runs work with no second copy of the secret; tests never find it (`no_real_circleci`). Tests never write the real journal (`no_real_journal`).
- **Regression runs.** The merge pipeline's `fire-regression-e2e` job starts a cloud scheduled task ("Regression End-to-End Feature Test") and prints its `claude.ai/code/cse_...` session. Its verdict is free text. `claude -p "/schedule ..."` run from a checkout can list its runs and read their logs (read only, one model call each), which is how a verdict can be read today. Not built into Cycle yet.
- **Questions to Elliot close themselves when their PR has merged.** The chief put a merge question to Elliot, answered the builder, and never closed the question; it also told Elliot a merged PR was still waiting because it spoke from memory. `ChiefOfStaff.sweep_resolved_questions` (every 2 minutes, `question_sweep_step`) closes an open question whose text asks him to merge or approve and whose PR links have all merged or closed, and tells the chief in its terminal so it does not ask again. Questions that name an open PR, or ask something else (a revert, a size exception), are left. The PR states it read are kept for the board (`prStates` on each question in `/api/state`, printed by `factory.sh questions` as "live from GitHub"). Chief rule 2l tells it to check live state before it reports any status and to close its own loop.
- **Stopped tickets say who has them.** An escalated ticket shows "With the chief: <stage> decision" (`stoppedOn` in the factory view) and sits under Parked; it is under Needs you only when a chief question for Elliot is open. It resumes by itself when the chief answers the escalation (`Factory.resume_after_answer`, wired from `chief.on_escalation_answered`) or when the builder pushes a new commit (`_resume_if_cleared`, at most 2 times).
- **Stage sessions survive a Cycle restart.** A stage stopped by Cycle (`session.asleep`) is resumed with `claude --resume <its own id>` and a short carry-on note when its transcript still exists for that round (`SessionManager._resumable_stage`); otherwise it starts fresh. Cycle-caused restarts are counted separately (`cycle_restarts`) and never escalate a reviewer.
- **When the Mac wakes** (`App.on_wake`): `nudge_cut_off` for sessions showing an API error, and `Factory.wake_stages` for every live stage session with no verdict and every builder fixing findings. The per-ticket nudge counter resets when a new stage or builder session starts.
- **Size exceptions.** The kit's size gate has no exemption except the file `spp-size-exception.json`, which only Cycle writes: `factory.sh size-exception <issue> "<reason>" [elliot|chief-of-staff]`, route `POST /api/factory/{id}/size-exception`, written to every state dir with `write_everywhere`. The builder hook denies any attempt to write it. Each grant is logged as an override.
- **Slow stage.** A stage with no verdict 45 minutes after it began (`STAGE_SLOW_SECONDS`, `state.stage_started_at`) is flagged once as "No verdict yet from the <stage> after N minutes", which puts the ticket under Needs you; the flag clears when the verdict arrives.
- **Trust prompt.** A stage session started in a checkout Claude has never opened (a new worktree of a repo not yet trusted) sits at "Yes, I trust this folder" forever. `_on_trust_prompt` spots it on the terminal, flags attention ("Waiting for you to trust the folder ...", which keeps the idle sleeper off it) and does not restart it; once the answer is given the flag clears. Answer it in the ticket's Terminal tab (arrow down to Yes, Enter); Claude remembers it per repository.
- **Approval wording for a re-review wait.** A PR awaiting a named reviewer's re-review that you have not posted to Slack, approved or queued shows "Ready for your approval" under Ready for review; once posted it is Parked.
- **A builder cannot stop without a status (2026-12-22).** A card said "Waiting for the builder to hand over" while the builder's chat said "handed over", because it never ran `phase.sh human` (SLM-2503; `nudge_green_ci` only covers phase `ci` and waits for quiet). The kit's Stop hook now enforces it: `handoverBounce` in `spp/hook.mjs` (kit repo, `~/.claude/spp/hook.mjs` is the same file) runs when a factory builder (`SPP_FACTORY=1`) stops with an open, non-draft PR. It lets the stop through when `spp-phase.json` says `human` (or `ci` while CI runs) dated at or after the head commit, or when a report is set (`GET /api/sessions/{id}/report`); otherwise it blocks with the exact command: CI green means `phase.sh human <url>`, CI running means `phase.sh ci <url>`, CI red means fix it or `report.sh`. It never blocks twice in a turn (`stop_hook_active`), never touches sub-agents, plan-mode builders without a PR or non-factory builders, and `~/.claude/spp/handover-bounce-off` turns it off. Test: `python3 tools/test_handover.py` in the kit. It only gets the builder to hand over to the factory's checks; Ready for review is still set by Cycle once every stage has passed or been skipped. `nudge_green_ci` stays as the backstop. Both this hook and `pr-check.mjs` (the `phase.sh human` gate) ignore `aviator/*` checks when deciding whether CI is green: `aviator/checks` stays pending until a human approves, so counting it deadlocked every hand-over (Elliot, 2026-12-22, q-1797934678-793f on SLM-2505).
- **A locked worktree never breaks a loop (2026-12-22).** `locks.BuilderLockedError` (a live builder already holds the worktree) used to escape from several unguarded `sessions.wake` calls and abort the whole tick. `ChiefOfStaff._deliver_answer` now holds the answer in `_held_wakes` and `_retry_held_wakes` sends it once the lock frees; the stack-retarget, red-CI nudge and blocked-PR-merged wakes in `commentwatch.py` log a warning and retry on a later tick. Any new `wake` call outside a route must catch it. Separately, `main.serve` exits the process when port 8770 is already held (a second copy would otherwise run the background loops beside the launchd one); the launchd copy restarts it.
- **A stage could not record its verdict (SLM-2713, 2026-12-22).** The kit's builder and reviewer guard (`safety` in `spp/hook.mjs`) denied any Bash command containing the word `dismissals` unless it ran `dismiss.sh`, even when the word was only inside a quoted `stage.sh` summary, so a reviewer that had decided "pass" could not record it and the ticket sat in Review. `plainStageCall` now exempts a plain `stage.sh done|note` call (no chaining, no substitution, no backticks); a real dismissals API call is still denied. Test: `python3 tools/test_stageguard.py` in the kit. A stuck stage with no verdict: read its screen, then type to it with `POST /api/sessions/{id}/send` with `{"text":"...","key":""}`; a non-empty `key` sends only that key and drops the text.
- **Builder files live in two git dirs.** Read `spp-*` files through `state_dirs(session)` (see "Two repos").
- **Tests must not touch the real overrides log:** `tests/conftest.py` redirects it. Do not add a test that writes under `~/.cycle-control`.

## The SPP agent kit (outside this repo)

Agents, skills and shell helpers live in `~/code/spp-agent-kit` (no remote) and are symlinked into `~/.claude/agents`, `~/.claude/skills` and `~/.claude/spp`. Edit the kit file, not the symlink target copy. Agents: `spp-builder`, `spp-reviewer`, `spp-intent-reviewer`, `spp-tripwire`, `spp-security-reviewer`, `spp-chief-of-staff`, `spp-product-manager`. The kit has uncommitted work from several people; stage only files you changed.

Helper scripts in `~/.claude/spp/` that builders and the chief call:
- `stage.sh done <role> <pass|changes|escalate> "<summary>"` records a reviewer verdict; `stage.sh note builder "<text>"` disputes a finding.
- `ask.sh "<question>"` asks the chief; `answer.sh <id> "<answer>"` answers a stage; `elliot.sh <id> "<question>" "<recommendation>"` raises something with Elliot.
- `phase.sh`, `gates.sh`, `requeue.sh`, `dismiss.sh`, `comment.sh` drive builder progress, gates and PR comment handling.
- `factory.sh` is the control surface (next section).

## Driving builders without the UI (the API)

Everything the UI does is plain HTTP on `http://127.0.0.1:8770`, JSON bodies. No auth, localhost only. `~/.claude/spp/factory.sh` wraps the factory calls:

```bash
~/.claude/spp/factory.sh state                          # tickets, stages, questions waiting for Elliot
~/.claude/spp/factory.sh questions                      # only the questions waiting for Elliot
~/.claude/spp/factory.sh start SLM-1234 [base-branch]   # start a builder in the factory
~/.claude/spp/factory.sh retry SLM-1234 "<binding ruling>"   # put a stopped ticket back to review
~/.claude/spp/factory.sh message SLM-1234 "<text>"      # message the live session
~/.claude/spp/factory.sh broadcast "<text>" [--tickets A,B] [--live-only] [--wake]
~/.claude/spp/factory.sh nuke SLM-1234                  # remove a ticket's worktree, stack and session (409 if a PR is open)
```

Raw routes you will use most (`curl -s -X POST -H 'Content-Type: application/json' -d '{...}' URL`):

| Route | Body | Does |
| --- | --- | --- |
| `GET /api/state` | | Everything the UI shows |
| `GET /api/factory` | | Factory state and open questions |
| `POST /api/start` | `{"issueId":"SLM-1","mode":"plan"\|"auto"}` | Start a builder |
| `POST /api/sessions/{id}/send` | `{"text":"...","key":""}` | Type into a builder's terminal |
| `POST /api/sessions/{id}/wake` | `{"force":false}` | Wake a sleeping builder |
| `POST /api/sessions/{id}/stop` | | Stop it |
| `POST /api/sessions/{id}/approve` | `{"labelOnly":false}` | Posts the stack to Slack and labels. Elliot's action; do not press it for him |
| `POST /api/factory/{id}/retry` | `{"ruling":"..."}` | Same as `factory.sh retry` |
| `POST /api/factory/{id}/message` | `{"text":"..."}` | Message a stage |
| `POST /api/factory/questions/{qid}/answer` | `{"answer":"..."}` | Answer a chief question as Elliot; only with his words |
| `POST /api/factory/chief/send` | `{"text":"..."}` | Talk to the chief |
| `GET /api/sessions/{id}/activity`, `/screen` | | A builder's recent activity or terminal text |

Before sending anything to a live builder, read `/screen` or `/activity` so you do not interrupt it mid-edit. Prefer `message` or `retry` with a specific, binding instruction over typing raw text into a terminal.

## Two repos: the worktree trap

`teams.json` gives each ticket a worktree path like `~/code/slm-1981` in Partner Platform. Street tickets are actually built in the Street repo elsewhere. `workpath.py` finds the real checkout from the PR's repo and branch (Linear branch names are `feature/slm-<n>`), and the factory stores it as `workPath` on the session next to `builderSessionId`. Use `session.checkout` (not `session.worktree`) whenever you run git, gh or a script about the PR, or tell a reviewer where the code is. `session.worktree` is still right for the builder's own lock and transcript lookup, because the builder conversation was opened there. The scripts (`phase.sh`, `comment.sh`, `stage.sh`) write `spp-*` files into the git dir of whichever checkout they run in, so a builder that moved between the two leaves files in both. Read them through `state_dirs(session)` (`statedirs.py`), never `session.git_dir` alone; `read_actions`, `read_requeue`, `read_progress`, `read_result`, `builder_replies` and `plan_context` take that list. Files a script reads from its own git dir (`spp-pr.json`, `spp-base`) go through `write_everywhere`.

## Reports: how a ticket says where it stands

Most statuses are worked out from facts in code (PR state, CI, approvals, factory stage). The few that only a builder or the chief can know, such as waiting on another PR or ticket or needing a decision, come as data and are never read from prose. `POST /api/sessions/{id}/report` takes `{"kind": "waiting_on_pr" | "waiting_on_ticket" | "needs_decision" | "clear", "waitingOn": ["#1856" | PR url | "SLM-2000"], "reason": "...", "owner": "elliot" | "chief" | "nobody", "by": "..."}`; `GET` returns it. It is stored on the session (`Session.report`, saved in `sessions.json`), sent to the board as `report`, and `report.py` validates it. `status.js` shows it first (`reportStage`), ahead of the older note parsing, which stays only as a fallback. A report clears when the builder wakes (`SessionManager.wake`), when every PR a `waiting_on_pr` report names has merged or closed (`sweep_reports`, checked every 2 minutes), or on `clear`. Builders and the chief use `~/.claude/spp/report.sh` (kit file, installed by `install.sh`). To add a new kind of wait, add it to `report.KINDS`, handle it in `reportStage` in `status.js`, and add a case to both test files.

## Changing what a ticket shows

Status rules live only in `ui/assets/status.js`, and it decides from stable `code` fields on the comment stage (`awaiting_re_review`, `changes_requested`, `merge_conflicts`, set in `comments.review_stage`), never by matching headline wording. When a rule needs to recognise a stage, give that stage a `code` in Python and test on it. Do not add bucket or headline logic to `app.js`. Add a case to `tests/js/status.test.mjs` (a `session()` fixture plus an assertion on `agentBucket`, `shownStage` or `planOf`) and run `node --test tests/js/status.test.mjs`. To see what the real board would show without a browser:

```bash
curl -s localhost:8770/api/state > /tmp/state.json
node -e "const {create}=require('./src/cyclecontrol/ui/assets/status.js');const d=require('/tmp/state.json');const st=create(()=>d);for(const s of d.sessions.filter(x=>!(x.comments&&x.comments.status&&x.comments.status.merged)))console.log(s.id,st.agentBucket(s),(st.shownStage(s)||{}).headline)"
```

Tests never search the real disk for a PR's checkout (`tests/conftest.py` stubs `workpath.locate`), so a factory test that needs a checkout sets `session.work_path` itself.

## Making a change safely

1. Read the neighbouring code and its test first. Match the existing style; no comments.
2. Write or extend a test, run `uv run pytest -q`, format and lint.
3. Python change: restart with launchctl and check the log for errors. JS change: reload.
4. For a visual change, try it against fake data on another port with its own state files, so the real sessions are untouched:
   `PORT=8771 STATE_FILE=/tmp/cc-demo/sessions.json COMMENTS_FILE=/tmp/cc-demo/comments.json JOURNAL_FILE=/tmp/cc-demo/journal.jsonl LOG_FILE=/tmp/cc-demo/log FACTORY_DIR=/tmp/cc-demo/factory uv run main.py --demo --no-window` then open http://127.0.0.1:8771/. Without the state-file overrides, demo mode shares `~/.cycle-control` with the live app.
5. Tell Elliot what changed and what you could not verify. Do not commit unless asked.
