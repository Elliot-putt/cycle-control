"""With a token, Slack posts and reads go through the web API; without one the Claude connector still runs."""

import pytest

from cyclecontrol import slack


@pytest.fixture(autouse=True)
def reset_token():
    yield
    slack.use_token("")


def fake_api(monkeypatch, replies):
    calls = type("Calls", (list,), {})()
    queries = {}

    def call(method, payload, query=False):
        calls.append((method, payload))
        queries[method] = query
        reply = replies[method]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(slack, "_call", call)
    calls.queries = queries
    return calls


def test_a_post_goes_through_the_api_and_returns_the_permalink(monkeypatch):
    slack.use_token("xoxp-1")
    calls = fake_api(
        monkeypatch,
        {
            "chat.postMessage": {"ok": True, "channel": "C1", "ts": "1.2"},
            "chat.getPermalink": {"ok": True, "permalink": "https://x.slack.com/archives/C1/p12"},
        },
    )
    link = slack.post_pr_link("claude", "C1", "Fix [a] & <b>", "https://github.com/o/r/pull/1")
    assert link == "https://x.slack.com/archives/C1/p12"
    method, payload = calls[0]
    assert method == "chat.postMessage" and payload["channel"] == "C1"
    assert payload["text"] == "<https://github.com/o/r/pull/1|Fix [a] &amp; &lt;b&gt;>"
    assert calls[1] == ("chat.getPermalink", {"channel": "C1", "message_ts": "1.2"})


def test_a_stack_is_one_message_with_a_line_per_pr(monkeypatch):
    slack.use_token("xoxp-1")
    calls = fake_api(
        monkeypatch,
        {
            "chat.postMessage": {"ok": True, "channel": "C1", "ts": "1.2"},
            "chat.getPermalink": {"ok": True, "permalink": "https://x.slack.com/p"},
        },
    )
    slack.post_pr_links(
        "claude",
        "C1",
        [("One", "https://github.com/o/r/pull/1"), ("Two", "https://github.com/o/r/pull/2")],
    )
    assert calls[0][1]["text"].splitlines() == [
        "<https://github.com/o/r/pull/1|One>",
        "<https://github.com/o/r/pull/2|Two>",
    ]


def test_an_api_error_is_a_slack_error(monkeypatch):
    slack.use_token("xoxp-1")
    fake_api(
        monkeypatch,
        {"chat.postMessage": slack.SlackError("Slack chat.postMessage failed: not_in_channel")},
    )
    with pytest.raises(slack.SlackError, match="not_in_channel"):
        slack.post_pr_link("claude", "C1", "T", "https://github.com/o/r/pull/1")


def test_reading_the_channel_maps_each_pr_to_its_newest_message(monkeypatch):
    slack.use_token("xoxp-1")
    fake_api(
        monkeypatch,
        {
            "conversations.history": {
                "ok": True,
                "messages": [
                    {"ts": "30.5", "text": "<https://github.com/o/r/pull/2|Two>"},
                    {
                        "ts": "20.5",
                        "text": "<https://github.com/o/r/pull/1|One> and <https://github.com/o/r/pull/2|Two>",
                    },
                    {"ts": "10.5", "text": "no links here"},
                ],
            }
        },
    )
    found = slack.posted_pr_links("claude", "C1", "sporthub")
    assert found == {
        "https://github.com/o/r/pull/2": "https://sporthub.slack.com/archives/C1/p305",
        "https://github.com/o/r/pull/1": "https://sporthub.slack.com/archives/C1/p205",
    }


def test_without_a_token_the_claude_connector_is_still_used(monkeypatch):
    slack.use_token("")
    called = []
    monkeypatch.setattr(slack, "_call", lambda *a: called.append(a))

    class Done:
        returncode = 0
        stdout = "https://x.slack.com/archives/C1/p1"
        stderr = ""

    monkeypatch.setattr(slack.subprocess, "run", lambda *a, **k: Done())
    link = slack.post_pr_link("claude", "C1", "T", "https://github.com/o/r/pull/1")
    assert link.startswith("https://x.slack.com") and called == []


def test_the_permalink_is_asked_for_in_the_query_string(monkeypatch):
    slack.use_token("xoxp-1")
    calls = fake_api(
        monkeypatch,
        {
            "chat.postMessage": {"ok": True, "channel": "C1", "ts": "1.2"},
            "chat.getPermalink": {"ok": True, "permalink": "https://x.slack.com/archives/C1/p12"},
        },
    )
    slack.post_pr_link("claude", "C1", "a", "https://github.com/o/r/pull/1")
    assert calls.queries["chat.getPermalink"] is True
    assert calls.queries["chat.postMessage"] is False
