"""The chief of staff: one long-lived Claude session that every factory stage can ask, and that only brings
Elliot what it cannot settle from its own decisions and rules.

Stage sessions and the factory write items to the inbox (`ask.sh`, or Cycle Control on an escalation). Cycle
Control puts each item in the chief of staff's terminal as a one-line pointer to a file. The chief of staff
answers with `answer.sh`, which lands in the outbox and is sent back to the asking session, or takes the
question to Elliot with `elliot.sh`, which lands in the questions file and on the home page.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cyclecontrol.journal import note
from cyclecontrol.locks import BuilderLockedError
from cyclecontrol.overrides import record_override
from cyclecontrol.pty import PtySession

logger = logging.getLogger(__name__)

AGENT = "spp-chief-of-staff"
KNOWLEDGE_DIR = Path("~/.claude/spp/chief-of-staff").expanduser()
KNOWLEDGE_FILES = ("rules.md", "decisions.md", "notes.md")
LINE = re.compile(r"\s*\n\s*")
SENT_KEPT = 200

START_PROMPT = (
    "You are the chief of staff for Elliot's software factory. Read your knowledge files now: "
    + ", ".join(f"{KNOWLEDGE_DIR}/{name}" for name in KNOWLEDGE_FILES)
    + ". Also read ~/.claude/spp/learnings/chief-of-staff.md, and skim the last lines of "
    "~/.cycle-control/factory/overrides.jsonl, where Elliot's overrides are logged. Re-read decisions.md and rules.md before answering anything. Items arrive here as single lines that "
    "point at a file; read the file, then answer. Wait for items; do nothing until one arrives."
)


def one_line(text: str, limit: int = 1500) -> str:
    return LINE.sub(" ", text).strip()[:limit]


def read_lines(path: Path, offset: int) -> tuple[list[dict[str, Any]], int]:
    """Complete JSON lines written after byte `offset`, and the new offset."""
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    items: list[dict[str, Any]] = []
    for raw in data[: end + 1].splitlines():
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict):
            items.append(item)
    return items, offset + end + 1


def append_line(path: Path, item: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        handle.write(json.dumps(item) + "\n")


REMIND_SECONDS = 1800
REMIND_CHECK_SECONDS = 60


PR_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
ASKS_TO_MERGE = re.compile(r"\b(merge|merging|approve|approval)\b", re.IGNORECASE)


class ChiefOfStaff:
    def __init__(
        self,
        settings: Any,
        sessions: Any,
        pty_factory: Callable[..., Any] = PtySession,
        notifier: Callable[[str, str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._pty_factory = pty_factory
        self._notify = notifier or (lambda title, message: None)
        self._clock = clock
        self._reminded: dict[str, float] = {}
        self._reminder_checked = 0.0
        self._lock = threading.Lock()
        self.pty: Any = None
        self._delivered: set[str] = set()
        self._replay_pending = False
        self._held_wakes: list[tuple[str, str]] = []
        self.dir = Path(settings.factory_dir).expanduser()
        self.home = self.dir / "chief-of-staff"
        self._offsets = self._load_offsets()
        self.on_comment_answered: Callable[[dict[str, Any], str], None] | None = None
        self.on_escalation_answered: Callable[[str, str], None] | None = None

    @property
    def inbox(self) -> Path:
        return self.dir / "inbox.jsonl"

    @property
    def outbox(self) -> Path:
        return self.dir / "outbox.jsonl"

    @property
    def questions(self) -> Path:
        return self.dir / "questions.jsonl"

    @property
    def items(self) -> Path:
        return self.dir / "items"

    def _load_offsets(self) -> dict[str, int]:
        try:
            raw = json.loads((self.dir / "offsets.json").read_text())
        except (OSError, ValueError):
            return {
                "inbox": self._size(self.inbox),
                "outbox": self._size(self.outbox),
                "questions": 0,
            }
        return {k: int(v) for k, v in raw.items()}

    @staticmethod
    def _size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def _save_offsets(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "offsets.json").write_text(json.dumps(self._offsets))

    def alive(self) -> bool:
        return self.pty is not None and self.pty.is_alive()

    def ensure_running(self) -> bool:
        """Start the session if it is not running. Returns True when this call started it."""
        with self._lock:
            if self.alive():
                return False
            self.home.mkdir(parents=True, exist_ok=True)
            self.items.mkdir(parents=True, exist_ok=True)
            self.pty = self._pty_factory(self._argv(), str(self.home), env={})
            self.pty.start()
            self._delivered = set()
            self._replay_pending = True
            logger.info("Started the chief of staff")
            return True

    def _argv(self) -> list[str]:
        s = self._settings
        argv = [s.claude_bin, "--agent", AGENT]
        if s.skip_permissions:
            argv.append("--dangerously-skip-permissions")
        if s.claude_model:
            argv += ["--model", s.claude_model]
        if any(self.home.glob("*")) and self._has_conversation():
            argv.append("--continue")
        else:
            argv += ["--name", "factory:chief-of-staff", START_PROMPT]
        return argv

    def _has_conversation(self) -> bool:
        from cyclecontrol.activity import newest_transcript

        return newest_transcript(self.home) is not None

    def stop(self) -> None:
        if self.alive():
            self.pty.terminate()

    def tell(self, text: str) -> bool:
        """Put one line in the chief of staff's terminal. False when it is not running."""
        if not self.alive():
            return False
        self.pty.write(one_line(text).encode())
        threading.Timer(0.2, self.pty.write, args=(b"\r",)).start()
        return True

    def submit(
        self, issue: str, role: str, kind: str, text: str, worktree: str = "", item_id: str = ""
    ) -> str:
        """An item for the chief of staff from Cycle Control itself, such as a factory escalation."""
        item_id = item_id or f"q-{int(self._clock())}-{uuid.uuid4().hex[:4]}"
        append_line(
            self.inbox,
            {
                "id": item_id,
                "at": self._clock(),
                "kind": kind,
                "issue": issue,
                "role": role,
                "worktree": worktree,
                "text": text,
            },
        )
        return item_id

    def tick(self) -> list[str]:
        acted: list[str] = []
        if not self.alive():
            return acted
        if self._replay_pending:
            self._replay_pending = False
            acted.extend(self._replay_outstanding())
        acted.extend(self._retry_held_wakes())
        inbox, self._offsets["inbox"] = read_lines(self.inbox, self._offsets.get("inbox", 0))
        for item in inbox:
            acted.append(self._deliver_to_chief(item))
        outbox, self._offsets["outbox"] = read_lines(self.outbox, self._offsets.get("outbox", 0))
        for answer in outbox:
            acted.append(self._deliver_answer(answer))
        questions, self._offsets["questions"] = read_lines(
            self.questions, self._offsets.get("questions", 0)
        )
        for question in questions:
            if question.get("type") == "question":
                self._notify(
                    f"{question.get('issue') or 'Factory'}: the chief of staff needs you",
                    one_line(str(question.get("text", "")), 160),
                )
                self._reminded[str(question.get("id"))] = self._clock()
                acted.append(f"question {question.get('id')} for Elliot")
        acted.extend(self._remind())
        if acted:
            self._save_offsets()
        return acted

    def _remind(self) -> list[str]:
        """Ask again about every question to Elliot still open after REMIND_SECONDS, and every REMIND_SECONDS after
        that, so a popup missed at the desk or on a locked Mac does not leave a ticket waiting for good."""
        now = self._clock()
        if now - self._reminder_checked < REMIND_CHECK_SECONDS:
            return []
        self._reminder_checked = now
        acted: list[str] = []
        open_now = self.open_questions()
        open_ids = {str(q.get("id")) for q in open_now}
        for gone in set(self._reminded) - open_ids:
            del self._reminded[gone]
        for question in open_now:
            key = str(question.get("id"))
            last = self._reminded.setdefault(key, now)
            if now - last < REMIND_SECONDS:
                continue
            self._reminded[key] = now
            self._notify(
                f"Still waiting on you: {question.get('issue') or 'Factory'}",
                one_line(str(question.get("text", "")), 160),
            )
            acted.append(f"reminded Elliot about {key}")
        return acted

    def has_open_item(self, issue_id: str, worktree: str = "") -> bool:
        """Whether the chief of staff has anything open on this ticket: an item it has not answered or closed, or a
        question put to Elliot. Asks name the ticket in their text rather than in their issue field, so all three are
        matched. Used to tell a ticket that is really with the chief from one a report only says is."""
        key = issue_id.lower()
        if any(str(q.get("issue", "")).lower() == key for q in self.open_questions()):
            return True
        settled: set[str] = set()
        for item in self._all_lines(self.outbox):
            settled.add(str(item.get("id")))
        for item in self._all_lines(self.questions):
            if item.get("type") == "answered":
                settled.add(str(item.get("id")))
        closed_routes = {
            k for k, v in self._routes().items() if isinstance(v, dict) and v.get("closed")
        }
        for item in self._all_lines(self.inbox):
            item_id = str(item.get("id"))
            if item_id in settled or item_id in closed_routes:
                continue
            haystack = " ".join(
                str(item.get(field, "")) for field in ("issue", "text", "worktree")
            ).lower()
            if key in haystack:
                return True
        return False

    def _all_lines(self, path: Path) -> list[dict[str, Any]]:
        lines, _ = read_lines(path, 0)
        return lines

    def _replay_outstanding(self) -> list[str]:
        """A fresh chief session has seen nothing: give it every inbox item that is neither answered nor closed."""
        settled: set[str] = set()
        offset = 0
        while True:
            lines, new = read_lines(self.outbox, offset)
            if new == offset:
                break
            offset = new
            settled.update(str(a.get("id")) for a in lines)
        offset = 0
        while True:
            lines, new = read_lines(self.questions, offset)
            if new == offset:
                break
            offset = new
            settled.update(str(q.get("id")) for q in lines if q.get("type") == "answered")
        routes = self._routes()
        acted: list[str] = []
        waiting = self.open_questions()
        if waiting:
            ids = ", ".join(f"{q.get('issue') or '?'} {q.get('id')}" for q in waiting)
            self.tell(
                f"[factory] New session. {len(waiting)} question(s) are already with Elliot and "
                f"must not be asked again: {ids}. Run `~/.claude/spp/factory.sh questions` for "
                f"their text and your recommendations."
            )
        offset = 0
        while True:
            lines, new = read_lines(self.inbox, offset)
            if new == offset:
                break
            offset = new
            for item in lines:
                item_id = str(item.get("id"))
                route = routes.get(item_id)
                closed = isinstance(route, dict) and route.get("closed")
                if item_id in settled or closed or item_id in self._delivered:
                    continue
                acted.append(self._deliver_to_chief(item))
        self._offsets["inbox"] = max(self._offsets.get("inbox", 0), offset)
        return acted

    def _session_for(self, item: dict[str, Any]) -> Any:
        issue = str(item.get("issue") or "")
        if issue:
            found = self._sessions.get(issue)
            if found is not None:
                return found
        tree = str(item.get("worktree") or "")
        for session in self._sessions.all():
            if tree and str(session.worktree) == tree:
                return session
        return None

    def _deliver_to_chief(self, item: dict[str, Any]) -> str:
        if str(item.get("id")) in self._delivered:
            return f"{item.get('id')} already given to this chief of staff session"
        self._delivered.add(str(item.get("id")))
        session = self._session_for(item)
        issue = session.issue.id if session is not None else str(item.get("issue") or "unknown")
        item = {**item, "issue": issue}
        self.items.mkdir(parents=True, exist_ok=True)
        path = self.items / f"{item['id']}.md"
        path.write_text(
            f"# {item['id']}: {item.get('kind', 'ask')} from {issue} ({item.get('role') or 'a stage'})\n\n"
            f"{item.get('text', '')}\n\n"
            f"Worktree: {item.get('worktree') or (session.worktree if session else 'unknown')}\n"
            f'Answer with: ~/.claude/spp/answer.sh {item["id"]} "<answer>"\n'
            f'Or take it to Elliot: ~/.claude/spp/elliot.sh {item["id"]} "<question>" "<your recommendation>"\n'
        )
        self.tell(
            f"[factory] {issue} {item.get('kind', 'ask')} {item['id']}: read {path} and answer it. "
            f"Check decisions.md and rules.md first."
        )
        item["issue"] = issue
        self._remember(item)
        return f"{item['id']} from {issue} given to the chief of staff"

    def _remember(self, item: dict[str, Any]) -> None:
        sent = self._sent()
        sent[item["id"]] = {
            "issue": item["issue"],
            "role": item.get("role", ""),
            "kind": item.get("kind", ""),
        }
        for key in list(sent)[:-SENT_KEPT]:
            del sent[key]
        (self.dir / "sent.json").write_text(json.dumps(sent))

    def _sent(self) -> dict[str, Any]:
        try:
            raw = json.loads((self.dir / "sent.json").read_text())
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    @property
    def _routes_path(self) -> Path:
        return self.dir / "comment-routes.json"

    def _routes(self) -> dict[str, Any]:
        try:
            raw = json.loads(self._routes_path.read_text())
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save_routes(self, routes: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._routes_path.write_text(json.dumps(routes))

    @staticmethod
    def comment_question_id(issue: str, pr_key: str, item_key: str) -> str:
        digest = hashlib.sha1(f"{issue}|{pr_key}|{item_key}".encode()).hexdigest()[:10]
        return f"rc-{digest}"

    def route_comment(
        self,
        issue: str,
        pr_key: str,
        item_key: str,
        text: str,
        worktree: str = "",
        meta: dict[str, Any] | None = None,
    ) -> str:
        """Hand one needs_you review comment to the chief, once. Returns the question id, or "" when it was
        already routed (after a restart, a poll or a re-mark the same comment never produces a second question)."""
        question_id = self.comment_question_id(issue, pr_key, item_key)
        with self._lock:
            routes = self._routes()
            if question_id in routes:
                return ""
            routes[question_id] = {
                "issue": issue,
                "pr": pr_key,
                "item": item_key,
                "at": self._clock(),
                "closed": False,
                "meta": meta or {},
            }
            self._save_routes(routes)
        self.submit(issue, "review-comment", "review-comment", text, worktree, item_id=question_id)
        return question_id

    def comment_route(self, question_id: str) -> dict[str, Any] | None:
        route = self._routes().get(question_id)
        return route if isinstance(route, dict) else None

    def comment_status(self, question_id: str) -> str:
        """ "you" once the chief escalated it into the open questions, otherwise "chief"."""
        route = self.comment_route(question_id)
        if route is None or route.get("closed"):
            return "you"
        open_ids = {str(q.get("id")) for q in self.open_questions()}
        return "you" if question_id in open_ids else "chief"

    def open_comment_routes(self) -> dict[str, dict[str, Any]]:
        return {
            k: v for k, v in self._routes().items() if isinstance(v, dict) and not v.get("closed")
        }

    def close_comment(self, question_id: str, reason: str) -> bool:
        """The comment is settled elsewhere: close its question so none is left orphaned. False if already closed."""
        with self._lock:
            routes = self._routes()
            route = routes.get(question_id)
            if not isinstance(route, dict) or route.get("closed"):
                return False
            route["closed"] = True
            self._save_routes(routes)
        if any(str(q.get("id")) == question_id for q in self.open_questions()):
            append_line(
                self.questions,
                {"type": "answered", "id": question_id, "at": self._clock(), "answer": reason},
            )
        if reason != "answered":
            self.tell(f"[factory] {question_id} is closed: {one_line(reason, 200)}. Drop it.")
        return True

    def _retry_held_wakes(self) -> list[str]:
        """Wake the builders whose worktree was locked when the chief's answer arrived, once it is free."""
        held, self._held_wakes = self._held_wakes, []
        acted: list[str] = []
        for issue, message in held:
            try:
                self._sessions.wake(issue, message, ignore_cap=True)
            except BuilderLockedError:
                self._held_wakes.append((issue, message))
                continue
            acted.append(f"held answer sent to {issue}")
        return acted

    def _deliver_answer(self, answer: dict[str, Any]) -> str:
        origin = self._sent().get(str(answer.get("id")), {})
        route = self.comment_route(str(answer.get("id")))
        if route is not None:
            origin = origin or {"issue": route.get("issue", "")}
            if route.get("closed"):
                return f"answer {answer.get('id')} ignored: the comment is already settled"
            self.close_comment(str(answer.get("id")), "answered")
            if self.on_comment_answered is not None:
                self.on_comment_answered(route, one_line(str(answer.get("text", ""))))
        self._close_open_question(str(answer.get("id")), str(answer.get("text", "")))
        issue = str(answer.get("issue") or origin.get("issue") or "")
        text = one_line(str(answer.get("text", "")))
        if not issue or not text:
            return f"answer {answer.get('id')} had nowhere to go"
        session = self._sessions.get(issue)
        if session is None:
            return f"answer {answer.get('id')}: no session for {issue}"
        message = f"The chief of staff answers your question ({answer.get('id')}): {text}"
        if session.pty.is_alive():
            session.send(text=message)
        else:
            try:
                self._sessions.wake(issue, message, ignore_cap=True)
            except BuilderLockedError as failure:
                logger.warning("Holding the chief's answer for %s: %s", issue, failure)
                self._held_wakes.append((issue, message))
                return f"answer {answer.get('id')} held for {issue}: its worktree is locked"
        note(f"{issue}: the chief of staff answered", text[:200])
        if origin.get("kind") == "escalate" and self.on_escalation_answered is not None:
            self.on_escalation_answered(issue, text)
        return f"answer {answer.get('id')} sent to {issue}"

    def _close_open_question(self, question_id: str, answer: str) -> None:
        """The chief settled a question it had put to Elliot: close it so the count and the list stop showing it."""
        if any(str(q.get("id")) == question_id for q in self.open_questions()):
            append_line(
                self.questions,
                {
                    "type": "answered",
                    "id": question_id,
                    "at": self._clock(),
                    "answer": one_line(answer),
                },
            )

    def sweep_resolved_questions(
        self, pr_state_of: Callable[[str], str], states: dict[str, str] | None = None
    ) -> list[str]:
        """Close each open question that only asks Elliot to merge or approve PRs which have since merged or closed, and
        tell the chief so it does not raise it again. `states` collects every PR state read, for the board to show."""
        closed: list[str] = []
        for question in self.open_questions():
            text = str(question.get("text", ""))
            urls = list(dict.fromkeys(PR_LINK.findall(text)))
            if not urls:
                continue
            seen = {url: pr_state_of(url) for url in urls}
            if states is not None:
                states.update(seen)
            if not ASKS_TO_MERGE.search(text) or any(
                s not in ("MERGED", "CLOSED") for s in seen.values()
            ):
                continue
            qid = str(question.get("id"))
            what = ", ".join(f"{u.rsplit('/', 1)[1]} {s.lower()}" for u, s in seen.items())
            self._close_open_question(qid, f"Closed by Cycle: PR {what}.")
            self.tell(
                f"[factory] Cycle closed your question {qid} to Elliot because the PR it asked him about is no longer "
                f"open ({what}). Check the ticket and carry it on; do not ask him again."
            )
            closed.append(qid)
        return closed

    def close_questions_for(self, issue: str, reason: str) -> None:
        """Close every open question about a ticket that has been shut down."""
        for question in self.open_questions():
            if str(question.get("issue")) == issue:
                self._close_open_question(str(question.get("id")), reason)

    def open_questions(self) -> list[dict[str, Any]]:
        asked: dict[str, dict[str, Any]] = {}
        answered: set[str] = set()
        offset = 0
        while True:
            items, new = read_lines(self.questions, offset)
            if new == offset:
                break
            offset = new
            for item in items:
                if item.get("type") == "question":
                    asked[str(item.get("id"))] = item
                elif item.get("type") == "answered":
                    answered.add(str(item.get("id")))
        return [q for key, q in asked.items() if key not in answered]

    def answer_question(self, question_id: str, answer: str) -> bool:
        asked = next((q for q in self.open_questions() if str(q.get("id")) == question_id), None)
        if asked is None:
            return False
        record_override(
            self._settings,
            "chief_question",
            str(asked.get("issue", "")),
            f"{asked.get('text', '')} (recommended: {asked.get('recommendation', '')})",
            answer,
            clock=self._clock,
        )
        append_line(
            self.questions,
            {"type": "answered", "id": question_id, "at": self._clock(), "answer": answer},
        )
        if self.comment_route(question_id) is not None:
            self._deliver_answer({"id": question_id, "text": answer})
            self.tell(
                f"[factory] Elliot answered {question_id}: {one_line(answer)}. It is already with the builder; "
                f"only record it in decisions.md (and rules.md if it generalises)."
            )
            return True
        self.tell(
            f"[factory] Elliot answered {question_id}: {one_line(answer)}. Relay it to the asker with "
            f"answer.sh, and record it in decisions.md (and rules.md if it generalises)."
        )
        return True

    def view(self) -> dict[str, Any]:
        return {
            "alive": self.alive(),
            "questions": self.open_questions(),
        }
