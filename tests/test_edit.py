"""v1.1 tests: the Edit button on the approval card (the form, the checks, and the apply_edit loop)."""

import pytest
from langgraph.types import Command

import app
from triagebot import config
from triagebot.services import llm
from triagebot.services import slack_ui
from triagebot.workflow import graph
from conftest import DRAFT

THREAD_TS = "1700000000.000005"
REPORTER = "U_REPORTER"
APPROVER = "U_APPROVER"  # the only approver in tests (conftest.py)
APPROVE = {"decision": "approve", "by": APPROVER}
ALL_CHANGES = {
    "summary": "Login fails with 401 on Android 14",
    "priority": "Low",
    "description": "The Android app rejects a correct password.",
    "steps_to_reproduce": "1. Open the app. 2. Type the password. 3. Tap Log in.",
    "expected": "The home screen opens.",
    "actual": "Error 401 is shown.",
    "environment": "Android 14, app 5.2.0",
}


def edit(changes, by=APPROVER):
    """The value the graph is resumed with when an approver saves the Edit form."""
    return {"decision": "edit", "by": by, "changes": changes}


@pytest.fixture
def bot(fake, posts, updates, triage, monkeypatch):
    """app.py using the test graph; records opened forms, private messages and the order of events."""
    monkeypatch.setattr(app, "triage", triage)
    recorded = {"forms": [], "ephemeral": [], "events": []}

    def fake_open_modal(trigger_id, view):
        """Remember the form instead of opening it in Slack."""
        recorded["forms"].append((trigger_id, view))
        recorded["events"].append("form")

    def fake_post_ephemeral(channel, thread_ts, user_id, text):
        """Remember the private message."""
        recorded["ephemeral"].append((channel, user_id, text))
        recorded["events"].append("ephemeral")

    monkeypatch.setattr(slack_ui, "open_modal", fake_open_modal)
    monkeypatch.setattr(slack_ui, "post_ephemeral", fake_post_ephemeral)
    return recorded


def start_report(triage):
    """Post a report with full details: it goes straight to the approval card."""
    event = {"type": "message", "channel": config.BUGS_CHANNEL_ID, "user": REPORTER,
             "text": "login broken", "ts": THREAD_TS}
    app.handle_message(event)
    assert state(triage)["waiting_for"] == "approval"


def state(triage):
    """The saved state of the test report."""
    return triage.get_state(app.run_config(THREAD_TS)).values


def click_edit(bot, user_id):
    """Simulate Bolt calling handle_edit_click for a click on Edit."""
    body = {"user": {"id": user_id}, "channel": {"id": config.APPROVAL_CHANNEL_ID}, "trigger_id": "trigger-1"}
    app.handle_edit_click(ack=lambda: bot["events"].append("ack"), body=body,
                          action={"action_id": "edit", "value": THREAD_TS})


def submit(triage, user_id, **typed):
    """Simulate saving the form: it starts filled with the current draft, `typed` replaces some values.

    Returns what ack() got. Slack sends None for an emptied box or a missing choice.
    """
    current = {**state(triage)["draft"], **typed}
    fields = {field: {slack_ui.INPUT_ACTION_ID: {"value": current[field]}} for field in slack_ui.EDIT_TEXT_FIELDS}
    selected = {"value": current["priority"]} if current["priority"] else None
    fields["priority"] = {slack_ui.INPUT_ACTION_ID: {"selected_option": selected}}
    view = {"private_metadata": THREAD_TS, "state": {"values": fields}}
    acks = []
    app.handle_edit_submit(ack=lambda **answer: acks.append(answer), body={"user": {"id": user_id}}, view=view)
    assert len(acks) == 1  # Slack needs exactly one answer
    return acks[0]


def test_edit_permissions():
    """Only approvers may edit."""
    assert app.can_click("edit", APPROVER, {"reporter_id": REPORTER}) is True
    assert app.can_click("edit", REPORTER, {"reporter_id": REPORTER}) is False
    assert app.can_click("edit", "U_STRANGER", {"reporter_id": REPORTER}) is False


def test_edit_click(bot, triage):
    """Ack comes first; a stranger gets a private no; an approver gets the form; after Create the form won't open."""
    start_report(triage)
    click_edit(bot, "U_STRANGER")
    assert bot["events"] == ["ack", "ephemeral"]
    assert bot["ephemeral"][-1] == (config.APPROVAL_CHANNEL_ID, "U_STRANGER", slack_ui.only_approvers_text())
    assert bot["forms"] == []

    click_edit(bot, APPROVER)
    assert bot["events"][2:] == ["ack", "form"]
    trigger_id, view = bot["forms"][0]
    assert trigger_id == "trigger-1"
    assert view["callback_id"] == slack_ui.EDIT_CALLBACK_ID

    app.run_graph(THREAD_TS, Command(resume=APPROVE), "approval")
    click_edit(bot, APPROVER)  # an old card on someone's screen
    assert bot["events"][4:] == ["ack", "ephemeral"]
    assert bot["ephemeral"][-1][2] == slack_ui.already_handled_text()
    assert len(bot["forms"]) == 1


def test_edit_form_fails_to_open(bot, triage, monkeypatch):
    """If Slack refuses to open the form, the approver is told privately instead of seeing nothing."""
    start_report(triage)

    def refuse(trigger_id, view):
        """Slack says no, e.g. because the trigger_id expired."""
        raise RuntimeError("expired_trigger_id")

    monkeypatch.setattr(slack_ui, "open_modal", refuse)
    click_edit(bot, APPROVER)
    assert bot["ephemeral"][-1] == (config.APPROVAL_CHANNEL_ID, APPROVER, slack_ui.edit_form_failed_text())


def test_edit_modal_prefilled():
    """The form shows every editable field with the draft's current value; only the summary is required."""
    report = graph.new_state(config.BUGS_CHANNEL_ID, THREAD_TS, REPORTER, "login broken")
    draft = {**DRAFT.model_dump(), "labels": ["triagebot"]}
    report["draft"] = draft
    view = slack_ui.edit_modal(report)

    assert view["private_metadata"] == THREAD_TS
    blocks = {block["block_id"]: block for block in view["blocks"]}
    assert [block["block_id"] for block in view["blocks"]] == [
        "summary", "priority", "description", "steps_to_reproduce", "expected", "actual", "environment",
    ]
    for field in slack_ui.EDIT_TEXT_FIELDS:
        assert blocks[field]["element"]["initial_value"] == draft[field]
        assert blocks[field]["optional"] is (field != "summary")
    assert blocks["summary"]["element"]["max_length"] == config.SUMMARY_MAX_CHARS
    assert blocks["description"]["element"]["multiline"] is True
    assert blocks["summary"]["element"]["multiline"] is False
    assert blocks["priority"]["element"]["initial_option"]["value"] == "High"
    assert [option["value"] for option in blocks["priority"]["element"]["options"]] == list(llm.PRIORITIES)
    assert "labels" not in blocks and "priority_reason" not in blocks  # set by code only


def test_edit_changes_and_errors():
    """Plain-code rules: keep only real changes, emptied fields become 'Not provided', limits apply."""
    draft = DRAFT.model_dump()
    assert graph.edit_changes(draft, draft) == {}
    assert graph.edit_changes({**draft, "summary": "  New title  "}, draft) == {"summary": "New title"}
    assert graph.edit_changes({**draft, "steps_to_reproduce": None}, draft) == {
        "steps_to_reproduce": slack_ui.NOT_PROVIDED,
    }

    assert graph.edit_errors({"summary": ""}) == {"summary": slack_ui.summary_empty_text()}
    assert graph.edit_errors({"summary": "x" * (config.SUMMARY_MAX_CHARS + 1)}) == {
        "summary": slack_ui.field_too_long_text(config.SUMMARY_MAX_CHARS),
    }
    assert graph.edit_errors({"actual": "x" * (config.EDIT_FIELD_MAX_CHARS + 1)}) == {
        "actual": slack_ui.field_too_long_text(config.EDIT_FIELD_MAX_CHARS),
    }
    assert graph.edit_errors({"priority": "Urgent"}) == {"priority": slack_ui.priority_invalid_text()}
    assert graph.edit_errors(ALL_CHANGES) == {}


def test_apply_edit(bot, fake, updates, triage):
    """An edit changes the fields, replaces the priority reason, updates the card with all buttons, and waits again."""
    start_report(triage)
    before = state(triage)["draft"]
    assert app.run_graph(THREAD_TS, Command(resume=edit(ALL_CHANGES)), "approval") is True

    after = state(triage)
    for field, value in ALL_CHANGES.items():
        assert after["draft"][field] == value
    assert after["draft"]["priority_reason"] == slack_ui.priority_changed_reason("High")
    assert after["draft"]["labels"] == before["labels"]
    assert after["edited_by"] == APPROVER
    assert after["waiting_for"] == "approval"
    assert fake["created"] == []  # an edit never writes to Jira

    card = updates[-1]
    assert card["ts"] == after["approval_msg_ts"]
    assert [button["action_id"] for button in card["buttons"]] == ["approve", "edit", "reject"]
    assert f"Summary:     {ALL_CHANGES['summary']}" in card["text"]
    assert f"Environment: {ALL_CHANGES['environment']}" in card["text"]
    assert f"✏️ Edited by <@{APPROVER}>" in card["text"]


def test_edit_then_approve(bot, fake, updates, triage):
    """The ticket is created with every edited value; the final card still says who edited."""
    start_report(triage)
    app.run_graph(THREAD_TS, Command(resume=edit(ALL_CHANGES)), "approval")
    app.run_graph(THREAD_TS, Command(resume=APPROVE), "approval")

    assert len(fake["created"]) == 1
    created = fake["created"][0]
    assert created["summary"] == ALL_CHANGES["summary"]
    assert created["priority"] == "Low"
    for field in ("description", "steps_to_reproduce", "expected", "actual", "environment"):
        assert ALL_CHANGES[field] in created["description"]
    assert "Priority reason: " + slack_ui.priority_changed_reason("High") in created["description"]
    assert "✏️ Edited by" in updates[-1]["text"]
    assert updates[-1]["buttons"] is None  # after Create the buttons disappear


def test_edit_submit_refused(bot, updates, triage):
    """Bad input and non-approvers get errors in the form, and the graph is not resumed."""
    start_report(triage)
    too_long = "x" * (config.EDIT_FIELD_MAX_CHARS + 1)
    assert submit(triage, APPROVER, summary="   ") == {
        "response_action": "errors", "errors": {"summary": slack_ui.summary_empty_text()},
    }
    assert submit(triage, APPROVER, description=too_long) == {
        "response_action": "errors", "errors": {"description": slack_ui.field_too_long_text(config.EDIT_FIELD_MAX_CHARS)},
    }
    assert submit(triage, APPROVER, priority=None) == {
        "response_action": "errors", "errors": {"priority": slack_ui.priority_invalid_text()},
    }
    assert submit(triage, REPORTER, summary="New title") == {
        "response_action": "errors", "errors": {"summary": slack_ui.only_approvers_text()},
    }
    assert submit(triage, APPROVER) == {}  # nothing changed: the form just closes
    assert state(triage)["draft"]["summary"] == DRAFT.summary
    assert state(triage)["edited_by"] is None
    assert updates == []


def test_emptied_field_becomes_not_provided(bot, triage):
    """Clearing a box (other than the summary) means 'unknown', like in the LLM's drafts."""
    start_report(triage)
    assert submit(triage, APPROVER, steps_to_reproduce=None) == {}
    assert state(triage)["draft"]["steps_to_reproduce"] == slack_ui.NOT_PROVIDED


def test_long_llm_text_is_kept(bot, fake, triage):
    """A field the approver didn't touch is never refused, even if the LLM wrote more than the limit."""
    long_steps = "Step. " * 400  # 2,400 characters, over EDIT_FIELD_MAX_CHARS
    fake["draft"] = DRAFT.model_copy(update={"steps_to_reproduce": long_steps})
    start_report(triage)

    assert submit(triage, APPROVER, priority="Low") == {}
    draft = state(triage)["draft"]
    assert draft["priority"] == "Low"
    assert draft["steps_to_reproduce"] == long_steps


def test_invalid_edit_never_reaches_the_draft(bot, triage):
    """Safety net: even if app.py's checks were skipped, wait_for_approval refuses a bad edit."""
    start_report(triage)
    for bad_changes in ({"summary": ""}, {"labels": ["anything"]}, {}):
        with pytest.raises(ValueError):
            triage.invoke(Command(resume=edit(bad_changes)), app.run_config(THREAD_TS))
    assert state(triage)["draft"]["summary"] == DRAFT.summary
    assert state(triage)["draft"]["labels"] == ["triagebot"]


def test_edit_after_creation(bot, fake, triage):
    """Saving the form after the ticket was created changes nothing."""
    start_report(triage)
    app.run_graph(THREAD_TS, Command(resume=APPROVE), "approval")
    assert submit(triage, APPROVER, summary="Too late") == {
        "response_action": "errors", "errors": {"summary": slack_ui.already_handled_text()},
    }
    assert fake["created"][0]["summary"] == DRAFT.summary
    assert state(triage)["draft"]["summary"] == DRAFT.summary


def test_edit_loses_the_race(bot, triage, monkeypatch):
    """If someone decides between the check and the lock, the approver gets a private 'already handled'."""
    start_report(triage)
    monkeypatch.setattr(app, "run_graph", lambda thread_ts, graph_input, expected_waiting_for: False)
    assert submit(triage, APPROVER, summary="New title") == {}  # the form closed
    assert bot["ephemeral"][-1] == (config.APPROVAL_CHANNEL_ID, APPROVER, slack_ui.already_handled_text())


def test_several_edits(bot, updates, triage):
    """Edits can follow each other; the last values win and the card is updated each time."""
    start_report(triage)
    assert submit(triage, APPROVER, summary="First new summary") == {}
    assert state(triage)["draft"]["priority_reason"] == DRAFT.priority_reason  # priority unchanged: reason stays

    assert submit(triage, APPROVER, summary="Second new summary", priority="Medium") == {}
    draft = state(triage)["draft"]
    assert draft["summary"] == "Second new summary"
    assert draft["priority"] == "Medium"
    assert state(triage)["waiting_for"] == "approval"
    assert len(updates) == 2
    assert all(update["buttons"] for update in updates)
