"""Phase 4 tests for app.py: which messages count, the state checks in run_graph, and reporter-only replies."""

from langgraph.types import Command

import app
from triagebot import config
from triagebot.services import slack_ui
from triagebot.workflow import graph
from conftest import FULL_DETAILS, NO_DETAILS

THREAD_TS = "1700000000.000003"
REPORTER = "U_REPORTER"
APPROVE = {"decision": "approve", "by": "U_APPROVER"}


def message(text="login broken", user=REPORTER, **extra):
    """A Slack message event in #bugs, like Bolt passes to handle_message; `extra` adds or overrides fields."""
    event = {"type": "message", "channel": config.BUGS_CHANNEL_ID, "user": user, "text": text, "ts": THREAD_TS}
    event.update(extra)
    return event


def test_message_kind():
    """Only real user messages with text in #bugs count; top-level ones are new reports, thread ones are replies."""
    reply_ts = "1700000000.000099"
    assert app.message_kind(message()) == "new"
    assert app.message_kind(message(subtype="file_share")) == "new"  # a screenshot plus text
    assert app.message_kind(message(thread_ts=THREAD_TS)) == "new"  # thread_ts == ts: still the top-level message
    assert app.message_kind(message(ts=reply_ts, thread_ts=THREAD_TS)) == "reply"
    assert app.message_kind(message(ts=reply_ts, thread_ts=THREAD_TS, subtype="thread_broadcast")) == "reply"
    assert app.message_kind(message(bot_id="B123")) == "ignore"  # bots, including ourselves
    assert app.message_kind(message(channel="C_OTHER")) == "ignore"
    assert app.message_kind(message(text="   ")) == "ignore"
    assert app.message_kind(message(subtype="file_share", text="")) == "ignore"  # only a screenshot
    assert app.message_kind(message(subtype="message_changed")) == "ignore"  # an edit
    assert app.message_kind(message(subtype="channel_join")) == "ignore"


def test_run_graph_runs_only_in_expected_state(fake, posts, updates, triage, monkeypatch):
    """A repeated message event, a reply nobody waits for, and a second approval are all refused."""
    monkeypatch.setattr(app, "triage", triage)
    fake["details"] = [NO_DETAILS, FULL_DETAILS]
    state = graph.new_state(config.BUGS_CHANNEL_ID, THREAD_TS, REPORTER, "login broken")

    assert app.run_graph(THREAD_TS, state, expected_waiting_for=None) is True
    assert app.run_graph(THREAD_TS, state, expected_waiting_for=None) is False  # Slack re-sent the event
    assert fake["calls"]["classify"] == 1

    assert app.run_graph(THREAD_TS, Command(resume="Android 14, error 401"), "reporter_reply") is True
    assert app.run_graph(THREAD_TS, Command(resume="one more reply"), "reporter_reply") is False  # waits for approval now

    assert app.run_graph(THREAD_TS, Command(resume=APPROVE), "approval") is True
    assert app.run_graph(THREAD_TS, Command(resume=APPROVE), "approval") is False  # a second click
    assert len(fake["created"]) == 1


def test_only_the_reporter_can_reply(fake, posts, triage, monkeypatch):
    """A reply in the thread from someone else is ignored; the reporter's reply resumes the graph."""
    monkeypatch.setattr(app, "triage", triage)
    fake["details"] = [NO_DETAILS, FULL_DETAILS]
    run = app.run_config(THREAD_TS)

    app.handle_message(message())
    assert triage.get_state(run).values["waiting_for"] == "reporter_reply"

    app.handle_message(message(text="same here!", user="U_OTHER", ts="1700000000.000010", thread_ts=THREAD_TS))
    assert triage.get_state(run).values["waiting_for"] == "reporter_reply"
    assert fake["calls"]["extract_details"] == 1  # the other user's reply was not used

    app.handle_message(message(text="Android 14, error 401", ts="1700000000.000011", thread_ts=THREAD_TS))
    assert triage.get_state(run).values["waiting_for"] == "approval"
    assert fake["calls"]["extract_details"] == 2


def test_permissions():
    """Only approvers decide; the reporter or an approver may answer the duplicate question."""
    state = {"reporter_id": REPORTER}
    approver = config.APPROVER_USER_IDS[0]  # "U_APPROVER" in tests (conftest.py)
    for action_id in ("approve", "reject"):
        assert app.can_click(action_id, approver, state) is True
        assert app.can_click(action_id, REPORTER, state) is False
        assert app.can_click(action_id, "U_STRANGER", state) is False
    for action_id in ("dup_same", "dup_different"):
        assert app.can_click(action_id, REPORTER, state) is True
        assert app.can_click(action_id, approver, state) is True
        assert app.can_click(action_id, "U_STRANGER", state) is False
    assert app.can_click("unknown_button", approver, state) is False


def test_handle_button(fake, posts, updates, triage, monkeypatch):
    """A click is acked first; a stranger is refused; an approver creates once; a second click is 'already handled'."""
    monkeypatch.setattr(app, "triage", triage)
    events = []  # ack calls and private messages, in order
    monkeypatch.setattr(
        slack_ui, "post_ephemeral",
        lambda channel, thread_ts, user_id, text: events.append(("ephemeral", user_id, text)),
    )
    app.handle_message(message())  # full details by default: straight to the approval card
    assert triage.get_state(app.run_config(THREAD_TS)).values["waiting_for"] == "approval"

    def click(action_id, user_id):
        """Simulate Bolt calling handle_button for a click on the approval card."""
        body = {"user": {"id": user_id}, "channel": {"id": config.APPROVAL_CHANNEL_ID}, "message": {"ts": "ts-card"}}
        app.handle_button(ack=lambda: events.append(("ack",)), body=body,
                          action={"action_id": action_id, "value": THREAD_TS})

    click("approve", "U_STRANGER")
    assert events == [("ack",), ("ephemeral", "U_STRANGER", slack_ui.only_approvers_text())]
    assert fake["created"] == []

    click("approve", "U_APPROVER")
    assert events[2] == ("ack",)
    assert len(fake["created"]) == 1
    assert triage.get_state(app.run_config(THREAD_TS)).values["decision"] == {"decision": "approve", "by": "U_APPROVER"}

    click("approve", "U_APPROVER")  # a double click
    assert events[-2:] == [("ack",), ("ephemeral", "U_APPROVER", slack_ui.already_handled_text())]
    assert len(fake["created"]) == 1
