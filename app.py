"""The Slack bot: Slack Bolt in Socket Mode. Run it with: python app.py

Every Slack event goes through run_graph(), which takes the thread's lock, checks the saved state,
and runs the graph inside try/except, so the app never crashes. See docs/PLAN.md section 8.
"""

import logging
import threading
from collections import defaultdict

from langgraph.types import Command
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from triagebot import config
from triagebot.services import llm
from triagebot.services import slack_ui
from triagebot.workflow import graph

logger = logging.getLogger(__name__)

# One lock per report thread. Bolt runs handlers in parallel threads, so two events for the same
# thread (a fast double click, two quick replies) could otherwise run the graph at the same time.
locks = defaultdict(threading.Lock)

# The compiled graph. Created in main(), not on import, so tests can import this file
# without connecting to Slack or opening data/triage.db.
triage = None


def run_config(thread_ts):
    """The LangGraph config for one report: thread_id = thread_ts of the original message."""
    return {"configurable": {"thread_id": thread_ts}}


def run_graph(thread_ts, graph_input, expected_waiting_for):
    """Run or resume one report's graph under its lock, only if it is in the expected state; never raises."""
    # expected_waiting_for=None means "start a new report": allowed only if the thread has no saved state.
    # Returns True if the graph ran, False if the thread was not in the expected state.
    with locks[thread_ts]:
        values = triage.get_state(run_config(thread_ts)).values
        # The check is inside the lock: a second event for the same thread waits here,
        # then sees the state the first event left behind.
        if expected_waiting_for is None:
            if values:
                return False  # Slack sent the same message event again
        elif values.get("waiting_for") != expected_waiting_for:
            return False  # e.g. the graph already moved on
        try:
            triage.invoke(graph_input, run_config(thread_ts))
        except Exception as error:
            logger.exception("thread=%s the graph failed", thread_ts)
            # A rate limit on every Gemini key is shown as exactly that, with the real error;
            # anything else gets the general message.
            if llm.is_rate_limited(error):
                text = slack_ui.rate_limited_text(error)
            else:
                text = slack_ui.error_text()
            try:
                slack_ui.post(config.BUGS_CHANNEL_ID, thread_ts, text)
            except Exception:
                logger.exception("thread=%s could not post the error message either", thread_ts)
        return True


def message_kind(event):
    """Decide what a Slack message event is: "ignore", "new" (a new report) or "reply" (in a report thread)."""
    if event.get("bot_id"):
        return "ignore"  # bot messages, including our own: no loops
    if event.get("channel") != config.BUGS_CHANNEL_ID:
        return "ignore"
    if not (event.get("text") or "").strip():
        return "ignore"  # e.g. only a screenshot: the bot reads text only
    subtype = event.get("subtype")
    thread_ts = event.get("thread_ts")
    is_top_level = thread_ts is None or thread_ts == event["ts"]
    if is_top_level and subtype in (None, "file_share"):
        return "new"
    # "thread_broadcast" = a thread reply sent with "Also send to #bugs" checked.
    if not is_top_level and subtype in (None, "file_share", "thread_broadcast"):
        return "reply"
    return "ignore"  # edits, deletes, joins, ...


def handle_message(event):
    """Start the graph for a new report, or pass the reporter's thread reply to the waiting graph."""
    kind = message_kind(event)
    if kind == "ignore":
        logger.info(
            "ignoring message ts=%s channel=%s subtype=%s bot=%s",
            event.get("ts"), event.get("channel"), event.get("subtype"), bool(event.get("bot_id")),
        )
        return
    text = event["text"].strip()

    if kind == "new":
        thread_ts = event["ts"]
        logger.info("thread=%s new message from %s", thread_ts, event["user"])
        state = graph.new_state(event["channel"], thread_ts, event["user"], text)
        if not run_graph(thread_ts, state, expected_waiting_for=None):
            logger.info("thread=%s already started, ignoring the repeated event", thread_ts)
        return

    thread_ts = event["thread_ts"]
    values = triage.get_state(run_config(thread_ts)).values
    if not values or event.get("user") != values["reporter_id"]:
        logger.info("thread=%s ignoring a reply from %s (not the reporter)", thread_ts, event.get("user"))
        return
    if run_graph(thread_ts, Command(resume=text), expected_waiting_for="reporter_reply"):
        logger.info("thread=%s resumed with the reporter's reply", thread_ts)
    else:
        logger.info("thread=%s ignoring the reporter's reply: not waiting for one", thread_ts)


# What each button answers, i.e. which wait it belongs to (state["waiting_for"]).
BUTTON_WAITS = {
    "dup_same": "duplicate_answer",
    "dup_different": "duplicate_answer",
    "approve": "approval",
    "reject": "approval",
}


def can_click(action_id, user_id, state):
    """Permission check in code: approvers decide and edit; the reporter or an approver answers the duplicate question."""
    if action_id in ("approve", "reject", "edit"):
        return user_id in config.APPROVER_USER_IDS
    if action_id in ("dup_same", "dup_different"):
        return user_id == state["reporter_id"] or user_id in config.APPROVER_USER_IDS
    return False


def button_answer(action_id, user_id):
    """The value the waiting graph is resumed with for a button click."""
    if action_id == "dup_same":
        return "same"
    if action_id == "dup_different":
        return "different"
    if action_id == "approve":
        return {"decision": "approve", "by": user_id}
    return {"decision": "reject", "by": user_id}


def handle_button(ack, body, action):
    """Handle a click on any of the four buttons: ack, check permission, then resume the graph."""
    ack()  # FIRST: Slack wants an answer within 3 seconds, and the graph can take longer
    action_id = action["action_id"]
    thread_ts = action["value"]  # every button carries the reporter's thread_ts
    user_id = body["user"]["id"]
    # Private replies appear where the button is: in the thread (duplicate question) or the channel (card).
    channel = body["channel"]["id"]
    reply_thread = body.get("message", {}).get("thread_ts")

    values = triage.get_state(run_config(thread_ts)).values
    if not values:
        logger.info("thread=%s %s click by %s: no saved report", thread_ts, action_id, user_id)
        slack_ui.post_ephemeral(channel, reply_thread, user_id, slack_ui.already_handled_text())
        return
    if not can_click(action_id, user_id, values):
        logger.info("thread=%s %s click by %s: not allowed", thread_ts, action_id, user_id)
        if action_id in ("approve", "reject"):
            text = slack_ui.only_approvers_text()
        else:
            text = slack_ui.only_reporter_or_approver_text()
        slack_ui.post_ephemeral(channel, reply_thread, user_id, text)
        return

    logger.info("thread=%s %s click by %s", thread_ts, action_id, user_id)
    resume = Command(resume=button_answer(action_id, user_id))
    if not run_graph(thread_ts, resume, expected_waiting_for=BUTTON_WAITS[action_id]):
        logger.info("thread=%s %s click by %s: already handled", thread_ts, action_id, user_id)
        slack_ui.post_ephemeral(channel, reply_thread, user_id, slack_ui.already_handled_text())


# --- The Edit button (v1.1): the click opens a form; saving the form resumes the graph ---

def handle_edit_click(ack, body, action):
    """Handle a click on Edit: ack, check the approver and that the card is still open, then open the form."""
    ack()  # FIRST, like every button
    thread_ts = action["value"]
    user_id = body["user"]["id"]
    channel = body["channel"]["id"]
    values = triage.get_state(run_config(thread_ts)).values
    if not can_click("edit", user_id, values):
        logger.info("thread=%s edit click by %s: not allowed", thread_ts, user_id)
        slack_ui.post_ephemeral(channel, None, user_id, slack_ui.only_approvers_text())
        return
    if values.get("waiting_for") != "approval":
        logger.info("thread=%s edit click by %s: already handled", thread_ts, user_id)
        slack_ui.post_ephemeral(channel, None, user_id, slack_ui.already_handled_text())
        return
    logger.info("thread=%s edit click by %s: opening the form", thread_ts, user_id)
    try:
        # Only quick local reads happened above: Slack accepts the trigger_id for just 3 seconds.
        slack_ui.open_modal(body["trigger_id"], slack_ui.edit_modal(values))
    except Exception:
        logger.exception("thread=%s could not open the edit form", thread_ts)
        slack_ui.post_ephemeral(channel, None, user_id, slack_ui.edit_form_failed_text())


def edit_values(view):
    """Read what the approver submitted in the Edit form: {draft field: value}."""
    fields = view["state"]["values"]  # {block_id: {action_id: {...}}}; each block_id is a draft field
    submitted = {}
    for field in slack_ui.EDIT_TEXT_FIELDS:
        submitted[field] = fields[field][slack_ui.INPUT_ACTION_ID]["value"]  # None if the box was emptied
    selected = fields["priority"][slack_ui.INPUT_ACTION_ID]["selected_option"]
    submitted["priority"] = selected["value"] if selected else None
    return submitted


def handle_edit_submit(ack, body, view):
    """Handle Save in the Edit form: check everything, show errors in the form, or close it and resume the graph."""
    thread_ts = view["private_metadata"]  # the form carries the report's thread_ts, like a button's value
    user_id = body["user"]["id"]
    values = triage.get_state(run_config(thread_ts)).values

    # Errors can only be shown in the form through ack(), so every check comes before it.
    if not can_click("edit", user_id, values):
        ack(response_action="errors", errors={"summary": slack_ui.only_approvers_text()})
        return
    if values.get("waiting_for") != "approval":
        ack(response_action="errors", errors={"summary": slack_ui.already_handled_text()})
        return
    changes = graph.edit_changes(edit_values(view), values["draft"])
    errors = graph.edit_errors(changes)
    if errors:
        ack(response_action="errors", errors=errors)
        return
    if not changes:
        ack()  # nothing changed: just close the form
        logger.info("thread=%s edit by %s: nothing changed", thread_ts, user_id)
        return

    ack()  # closes the form
    logger.info("thread=%s edit saved by %s: %s", thread_ts, user_id, sorted(changes))
    edit = {"decision": "edit", "by": user_id, "changes": changes}
    if not run_graph(thread_ts, Command(resume=edit), expected_waiting_for="approval"):
        # Someone decided in the moment between the check above and taking the lock.
        logger.info("thread=%s edit by %s: already handled", thread_ts, user_id)
        slack_ui.post_ephemeral(config.APPROVAL_CHANNEL_ID, None, user_id, slack_ui.already_handled_text())


def main():
    """Connect to Slack with Socket Mode and handle events until stopped with Ctrl+C."""
    global triage
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs every request at INFO; too noisy

    triage = graph.build_graph(graph.open_checkpointer())
    app = App(token=config.SLACK_BOT_TOKEN)  # checks the bot token with Slack once at startup
    slack_ui.set_client(app.client)
    app.event("message")(handle_message)
    for action_id in BUTTON_WAITS:
        app.action(action_id)(handle_button)
    app.action("edit")(handle_edit_click)  # Edit opens a form instead of resuming the graph
    app.view(slack_ui.EDIT_CALLBACK_ID)(handle_edit_submit)  # Save in that form
    try:
        SocketModeHandler(app, config.SLACK_APP_TOKEN).start()  # blocks until Ctrl+C
    except KeyboardInterrupt:
        logger.info("Stopped.")


if __name__ == "__main__":
    main()
