"""Posts PR links to Slack and reads which ones the channel already has.

With SLACK_TOKEN in .env this is the Slack web API: direct calls, no Claude run, and a token that owns the post (a
user token posts as you). Without a token it falls back to a background `claude -p` run through your Slack connector.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

SEND_TOOL = "mcp__claude_ai_Slack__slack_send_message"
DRAFT_TOOL = "mcp__claude_ai_Slack__slack_send_message_draft"
READ_TOOL = "mcp__claude_ai_Slack__slack_read_channel"
# A background `claude -p` run can see a Slack plugin's server instead of the claude.ai connector, so the same tool
# is also allowed under the names the `slack` plugin and the org-synced `engineering` plugin give it.
PLUGIN_PREFIXES = ("mcp__plugin_slack_slack__", "mcp__plugin_engineering_slack__")
LINK = re.compile(r"https://[^\s)>\]]*slack\.com[^\s)>\]]*")
PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


def allowed_names(tool: str) -> str:
    short = tool.rsplit("__", 1)[-1]
    return ",".join([tool, *(prefix + short for prefix in PLUGIN_PREFIXES)])


API = "https://slack.com/api/"
API_TIMEOUT_SECONDS = 20
_token = ""


class SlackError(RuntimeError):
    pass


def use_token(token: str) -> None:
    """Set the Slack API token for this process; an empty one keeps the Claude connector fallback."""
    global _token
    _token = (token or "").strip()


def _call(method: str, payload: dict, query: bool = False) -> dict:
    """Call a Slack method. Read methods such as chat.getPermalink reject a JSON body, so they take a query string."""
    headers = {"Authorization": f"Bearer {_token}"}
    if query:
        request = urllib.request.Request(
            f"{API}{method}?{urllib.parse.urlencode(payload)}", headers=headers
        )
    else:
        headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(
            API + method, data=json.dumps(payload).encode(), headers=headers
        )
    try:
        with urllib.request.urlopen(request, timeout=API_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode())
    except (OSError, ValueError, urllib.error.URLError) as failure:
        raise SlackError(f"Slack {method} failed: {failure}") from failure
    if not isinstance(data, dict) or not data.get("ok"):
        error = data.get("error", "unknown error") if isinstance(data, dict) else "bad reply"
        raise SlackError(f"Slack {method} failed: {error}")
    return data


def mrkdwn_link(title: str, url: str) -> str:
    safe = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "¦")
    return f"<{url}|{safe}>"


def api_post(channel_id: str, lines: list[tuple[str, str]]) -> str:
    text = "\n".join(mrkdwn_link(t, u) for t, u in lines)
    sent = _call("chat.postMessage", {"channel": channel_id, "text": text, "unfurl_links": False})
    link = _call(
        "chat.getPermalink", {"channel": sent["channel"], "message_ts": sent["ts"]}, query=True
    )
    return str(link["permalink"])


def posts_from_history(messages: list, team_domain: str, channel_id: str) -> dict[str, str]:
    """PR URL -> permalink of the newest message that carries it; `messages` arrive newest first."""
    found: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        ts = str(message.get("ts", ""))
        for url in PR_URL.findall(str(message.get("text", ""))):
            if ts and url not in found:
                found[url] = permalink(team_domain, channel_id, ts)
    return found


def link_message(title: str, url: str) -> str:
    escaped = title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    return f"[{escaped}]({url})"


def prompt_for(channel_id: str, message: str, tool: str) -> str:
    name = tool.rsplit("__", 1)[-1]
    return (
        f'Call the {name} tool exactly once with channel_id "{channel_id}" and this message, character for character:\n'
        f"{message}\n"
        "Add nothing else. Then reply with only the link the tool returns."
    )


def _lines_of(message: str) -> list[tuple[str, str]]:
    pairs = []
    for line in message.splitlines():
        match = re.fullmatch(r"\[(.*)\]\((https://[^)]+)\)", line)
        if match:
            pairs.append((re.sub(r"\\([\\\[\]])", r"\1", match.group(1)), match.group(2)))
    return pairs


def post_pr_link(
    claude_bin: str, channel_id: str, title: str, url: str, draft: bool = False
) -> str:
    return _post(claude_bin, channel_id, link_message(title, url), draft)


def post_pr_links(
    claude_bin: str, channel_id: str, prs: list[tuple[str, str]], draft: bool = False
) -> str:
    """A stack goes to Slack as one message, one link per line, so the channel sees it as a single post."""
    return _post(claude_bin, channel_id, "\n".join(link_message(t, u) for t, u in prs), draft)


def _post(claude_bin: str, channel_id: str, message: str, draft: bool) -> str:
    if _token and not draft:
        return api_post(channel_id, _lines_of(message))
    tool = DRAFT_TOOL if draft else SEND_TOOL
    argv = [
        claude_bin,
        "-p",
        "--model",
        "haiku",
        "--max-turns",
        "8",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--allowedTools",
        f"{allowed_names(tool)},ToolSearch",
    ]
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run(
            argv,
            input=prompt_for(channel_id, message, tool),
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
            cwd=cwd,
        )
    reply = result.stdout.strip()
    found = LINK.search(reply)
    if result.returncode != 0 or not found:
        raise SlackError(f"Slack post failed: {(reply or result.stderr).strip()[:200]}")
    return found.group(0)


def read_prompt(channel_id: str, limit: int) -> str:
    return (
        f'Call the slack_read_channel tool exactly once for channel_id "{channel_id}", the most recent {limit} messages. '
        "Then reply with only a JSON array, no prose and no code fence: one object per GitHub pull request URL found "
        'in a message, with keys "pr" (the URL) and "ts" (that message\'s ts). A message with several PR URLs gives '
        "several objects. An empty array when there are none."
    )


def permalink(team_domain: str, channel_id: str, ts: str) -> str:
    return f"https://{team_domain}.slack.com/archives/{channel_id}/p{ts.replace('.', '')}"


def parse_posted(reply: str, team_domain: str, channel_id: str) -> dict[str, str]:
    """PR URL -> permalink of the newest channel message that carries it."""
    start, end = reply.find("["), reply.rfind("]")
    if start < 0 or end < start:
        raise SlackError(f"Slack read gave no list: {reply.strip()[:200]}")
    try:
        items = json.loads(reply[start : end + 1])
    except ValueError as bad:
        raise SlackError(f"Slack read gave bad JSON: {reply.strip()[:200]}") from bad
    found: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        url = PR_URL.match(str(item.get("pr", "")))
        ts = str(item.get("ts", ""))
        if url and ts and url.group(0) not in found:
            found[url.group(0)] = permalink(team_domain, channel_id, ts)
    return found


def posted_pr_links(
    claude_bin: str, channel_id: str, team_domain: str, limit: int = 60
) -> dict[str, str]:
    """Every PR link in the channel's recent messages, whoever posted it, with the message it sits in."""
    if _token:
        history = _call("conversations.history", {"channel": channel_id, "limit": limit})
        return posts_from_history(history.get("messages") or [], team_domain, channel_id)
    argv = [
        claude_bin,
        "-p",
        "--model",
        "haiku",
        "--max-turns",
        "6",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--allowedTools",
        f"{allowed_names(READ_TOOL)},ToolSearch",
    ]
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run(
            argv,
            input=read_prompt(channel_id, limit),
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
            cwd=cwd,
        )
    if result.returncode != 0:
        raise SlackError(f"Slack read failed: {(result.stdout or result.stderr).strip()[:200]}")
    return parse_posted(result.stdout, team_domain, channel_id)
