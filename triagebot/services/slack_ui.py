"""Everything the bot says, in Slack and in Jira.

Two modes: once app.py calls set_client(), messages go to real Slack. Without a client (cli.py and
the tests) they are printed to the terminal instead.
"""

import time

from triagebot import config
from triagebot.services import llm

# Fixed follow-up questions (docs/PLAN.md section 4). They come from code, not from the LLM,
# so they are always the same and easy to test.
QUESTIONS = {
    "platform": "Which device, OS, browser or app version were you using?",
    "steps_or_error": "What steps lead to the problem, or what exact error message did you see?",
}

_client = None  # the Slack WebClient; None means print mode


def set_client(client):
    """Switch from print mode to real Slack (app.py calls this once at startup)."""
    global _client
    _client = client


# --- Posting and editing messages ---

def _blocks(text, buttons):
    """Build a Block Kit message: the text, plus a row of buttons."""
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "actions", "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": button["text"]},
                "action_id": button["action_id"],
                "value": button["value"],
            }
            for button in buttons
        ]},
    ]


def post(channel, thread_ts, text, buttons=None):
    """Post a message (in a thread when thread_ts is given) and return its ts."""
    if _client is None:
        if thread_ts is None:
            print(f"\n[TriageBot -> channel {channel}]\n{text}")
        else:
            print(f"\n[TriageBot -> channel {channel}, thread {thread_ts}]\n{text}")
        if buttons:
            print("  ".join(f"[{button['text']}]" for button in buttons))
        # Slack gives every message a ts. Print mode makes a similar one, so the message can be "edited" later.
        return f"{time.time():.6f}"

    blocks = None
    if buttons:
        blocks = _blocks(text, buttons)
    # `text` is always sent too: Slack shows it in notifications. None values are left out by slack_sdk.
    response = _client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, blocks=blocks)
    return response["ts"]


def post_ephemeral(channel, thread_ts, user_id, text):
    """Show a private message that only one user can see (e.g. "Only approvers can do this.")."""
    if _client is None:
        print(f"\n[TriageBot -> only {user_id}, channel {channel}]\n{text}")
        return
    _client.chat_postEphemeral(channel=channel, thread_ts=thread_ts, user=user_id, text=text)


def update(channel, ts, text, buttons=None):
    """Replace the text of an earlier message; its buttons disappear unless new ones are given."""
    if _client is None:
        print(f"\n[TriageBot edits message {ts} in channel {channel}]\n{text}")
        if buttons:
            print("  ".join(f"[{button['text']}]" for button in buttons))
        return
    if buttons:
        _client.chat_update(channel=channel, ts=ts, text=text, blocks=_blocks(text, buttons))
        return
    # New text without blocks: Slack then removes the old blocks, so the buttons disappear.
    _client.chat_update(channel=channel, ts=ts, text=text)


def open_modal(trigger_id, view):
    """Open a pop-up form (a modal) for the user who clicked; trigger_id comes from that click."""
    if _client is None:
        print(f"\n[TriageBot opens a form: {view['title']['text']}]")
        return
    # Slack accepts a trigger_id for only 3 seconds after the click.
    _client.views_open(trigger_id=trigger_id, view=view)


# --- Buttons. Their value is always the reporter's thread_ts, so a click can find the right conversation. ---

def duplicate_buttons(thread_ts):
    """The two answer buttons under the duplicate question."""
    return [
        {"text": "Yes, same bug", "action_id": "dup_same", "value": thread_ts},
        {"text": "No, different", "action_id": "dup_different", "value": thread_ts},
    ]


def approval_buttons(thread_ts):
    """The three buttons on the approval card."""
    return [
        {"text": "Create ticket", "action_id": "approve", "value": thread_ts},
        {"text": "Edit", "action_id": "edit", "value": thread_ts},
        {"text": "Reject", "action_id": "reject", "value": thread_ts},
    ]


# --- Texts in the reporter's thread ---

def thanks_text(reporter_id):
    """The first reply in the thread, once a message is recognised as a bug."""
    return f"👀 Thanks <@{reporter_id}>! Looking into this."


def questions_text(missing):
    """The follow-up message: one bullet per missing item, taken from the fixed QUESTIONS."""
    lines = ["To make a good ticket I need a bit more info:"]
    for item in missing:
        lines.append(f"• {QUESTIONS[item]}")
    lines.append("Just reply in this thread.")
    return "\n".join(lines)


def duplicate_question_text(duplicate):
    """Ask the reporter whether the likely duplicate is the same problem."""
    return (
        f"This looks like *{duplicate['key']}: {duplicate['summary']}* "
        f"(status: {duplicate['status']}). Is it the same problem?"
    )


def linked_text(duplicate):
    """Tell the reporter their report was added to the existing issue."""
    return f"🔗 Linked to {duplicate['key']} and added your report as a comment. Follow it here: {duplicate['url']}"


def sent_for_approval_text():
    """Tell the reporter the draft went to the approvers."""
    return "📝 I drafted a ticket and sent it to the team for review."


def created_text(key, url):
    """Tell the reporter the ticket was created."""
    return f"✅ Created {key}: {url}"


def rejected_text(approver_id):
    """Tell the reporter the team decided not to create a ticket."""
    return f"The team reviewed this and won't create a ticket right now (reviewed by <@{approver_id}>)."


def error_text():
    """Posted in the thread when processing a report crashes."""
    return "⚠️ I hit a problem processing this. A human will take a look."


ERROR_DETAIL_MAX_CHARS = 200  # how much of the real error message rate_limited_text() shows


def rate_limited_text(error):
    """Posted in the thread when Gemini is rate-limited on every API key: says so, with the real error, shortened."""
    detail = " ".join(str(error).split())  # the real error message on one line
    for key in config.GOOGLE_API_KEYS:
        detail = detail.replace(key, "[key hidden]")  # safety net: never show a key, even if an error had one
    if len(detail) > ERROR_DETAIL_MAX_CHARS:
        detail = detail[:ERROR_DETAIL_MAX_CHARS] + "…"
    return (
        "⚠️ The AI service is rate-limited on every API key, so I had to stop here.\n"
        f"Error: {detail}\n"
        "Your report is saved where it stopped. A human will take a look."
    )


# --- Private (ephemeral) replies to button clicks ---

def only_approvers_text():
    """Someone who isn't an approver clicked Create or Reject."""
    return "Only approvers can do this."


def only_reporter_or_approver_text():
    """Someone else clicked a duplicate-question button."""
    return "Only the reporter or an approver can answer this."


def already_handled_text():
    """The button was clicked after the decision was already made."""
    return "This was already handled."


# --- The approval card in #bug-approvals ---

def thread_reference(channel, thread_ts):
    """Where the report lives in Slack: a real link in Slack mode, channel and ts in print mode."""
    if _client is None:
        return f"channel {channel}, thread {thread_ts}"
    # Read-only call; a bot token needs no extra scope for it.
    return _client.chat_getPermalink(channel=channel, message_ts=thread_ts)["permalink"]


def approval_card_text(state):
    """The approval card: the draft, who reported it and where, and a warning if details are missing."""
    draft = state["draft"]
    lines = [
        "🐞 New bug ticket draft",
        f"Summary:     {draft['summary']}",
        f"Priority:    {draft['priority']} ({draft['priority_reason']})",
        f"Environment: {draft['environment']}",
        f"Steps:       {draft['steps_to_reproduce']}",
        f"Expected:    {draft['expected']}",
        f"Actual:      {draft['actual']}",
        f"Labels:      {', '.join(draft['labels'])}",
        f"Reporter:    <@{state['reporter_id']}>",
        f"Slack:       {thread_reference(state['channel'], state['thread_ts'])}",
    ]
    if state["missing"]:
        lines.append("⚠️ Needs more info")
    # .get(): reports saved before the Edit button existed have no "edited_by" in their state.
    if state.get("edited_by"):
        lines.append(f"✏️ Edited by <@{state['edited_by']}>")
    return "\n".join(lines)


def card_created_text(card_text, key, approver_id):
    """The approval card after Create: the same draft plus a status line (the edit removes the buttons)."""
    return f"{card_text}\n✅ Created {key} · approved by <@{approver_id}>"


def card_rejected_text(card_text, approver_id):
    """The approval card after Reject: the same draft plus a status line (the edit removes the buttons)."""
    return f"{card_text}\n❌ Rejected by <@{approver_id}>"


# --- The Edit form (a Slack modal) for the approval card (v1.1) ---

EDIT_CALLBACK_ID = "edit_draft"  # app.py listens for submissions of this form
INPUT_ACTION_ID = "input"  # every field of the form uses this action_id; its block_id is the draft field's name

# The text fields of the draft an approver may change, in form order: draft field -> (label, several lines?).
# The priority is a dropdown (below). Labels and the priority reason are set by code, never in the form.
EDIT_TEXT_FIELDS = {
    "summary": ("Summary", False),
    "description": ("Description", True),
    "steps_to_reproduce": ("Steps to reproduce", True),
    "expected": ("Expected", True),
    "actual": ("Actual", True),
    "environment": ("Environment", False),
}
NOT_PROVIDED = "Not provided"  # what the draft says when something is unknown (the LLM uses the same words)


def _option(text):
    """One choice in a Slack dropdown."""
    return {"text": {"type": "plain_text", "text": text}, "value": text}


def _text_input(field, value):
    """One text box of the Edit form, filled in with the draft's current value."""
    label, multiline = EDIT_TEXT_FIELDS[field]
    element = {"type": "plain_text_input", "action_id": INPUT_ACTION_ID, "initial_value": value, "multiline": multiline}
    if field == "summary":
        element["max_length"] = config.SUMMARY_MAX_CHARS  # Slack stops typing at the limit
    # The other fields are checked in graph.edit_errors() instead, and only when changed: a long text the
    # LLM wrote must still open in the form.
    return {
        "type": "input",
        "block_id": field,
        "label": {"type": "plain_text", "text": label},
        "element": element,
        # Slack requires every box unless it is optional. Only the summary is required; an emptied
        # field becomes "Not provided" (graph.edit_changes).
        "optional": field != "summary",
    }


def edit_modal(state):
    """The Edit form, filled in with the draft's current text fields and priority."""
    draft = state["draft"]
    blocks = [_text_input(field, draft[field]) for field in EDIT_TEXT_FIELDS]
    priority = {
        "type": "input",
        "block_id": "priority",
        "label": {"type": "plain_text", "text": "Priority"},
        "element": {
            "type": "static_select",
            "action_id": INPUT_ACTION_ID,
            "options": [_option(priority) for priority in llm.PRIORITIES],
            "initial_option": _option(draft["priority"]),
        },
    }
    blocks.insert(1, priority)  # right after the summary
    return {
        "type": "modal",
        "callback_id": EDIT_CALLBACK_ID,
        "private_metadata": state["thread_ts"],  # which report this form is about (like a button's value)
        "title": {"type": "plain_text", "text": "Edit ticket draft"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def summary_empty_text():
    """Error under the summary field in the Edit form."""
    return "The summary can't be empty."


def field_too_long_text(limit):
    """Error under a text field of the Edit form."""
    return f"Keep this to {limit} characters or fewer."


def edit_form_failed_text():
    """Private reply when Slack refused to open the Edit form (e.g. the click was too long ago)."""
    return "I couldn't open the edit form. Please click Edit again."


def priority_invalid_text():
    """Error under the priority field in the Edit form."""
    return "Pick one of the priorities in the list."


def priority_changed_reason(old_priority):
    """Replaces the LLM's priority reason when an approver changes the priority (shown on the card and in Jira)."""
    return f"Changed from {old_priority} by an approver."


# --- Texts written to Jira. Jira can't show <@U123> mentions, so these use the plain user ID. ---

def jira_comment_text(state):
    """The comment added to an existing issue when the reporter confirms it is the same bug."""
    return (
        f"Also reported in Slack by user {state['reporter_id']}: {state['messages'][0]}\n"
        f"Slack: {thread_reference(state['channel'], state['thread_ts'])}"
    )


def jira_description_text(state):
    """The description of a new Jira issue, built from the approved draft."""
    draft = state["draft"]
    return "\n".join([
        draft["description"],
        f"Steps to reproduce: {draft['steps_to_reproduce']}",
        f"Expected: {draft['expected']}",
        f"Actual: {draft['actual']}",
        f"Environment: {draft['environment']}",
        f"Priority reason: {draft['priority_reason']}",
        f"Reported in Slack by user {state['reporter_id']} ({thread_reference(state['channel'], state['thread_ts'])})",
    ])
