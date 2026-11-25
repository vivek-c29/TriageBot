"""The LangGraph workflow (docs/PLAN.md section 3): classify, duplicate check, follow-up questions,
draft, human approval, and only then the Jira write.

Each node is a plain function: it gets the whole state and returns only the fields it changes.
Every wait is split in two nodes (post, then wait), because a resumed node runs again from its first line.
"""

import logging
import os
import sqlite3

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from triagebot import config
from triagebot.services import jira_client
from triagebot.services import llm
from triagebot.services import search_index
from triagebot.services import slack_ui
from triagebot.workflow import agent
from triagebot.workflow.state import TriageState

logger = logging.getLogger(__name__)


def new_state(channel, thread_ts, reporter_id, text):
    """Return the starting state for a new bug report."""
    return {
        "channel": channel,
        "thread_ts": thread_ts,
        "reporter_id": reporter_id,
        "messages": [text],
        "is_bug": False,
        "classify_reason": "",
        "duplicate": None,
        "duplicate_answer": None,
        "details": {},
        "missing": [],
        "questions_asked": 0,
        "draft": {},
        "waiting_for": None,
        "approval_msg_ts": None,
        "decision": None,
        "edited_by": None,
        "jira_key": None,
        "outcome": None,
    }


# --- Plain-code helpers (no LLM) ---

def _is_empty(value):
    """Return True if a detail is unknown: None or only spaces."""
    return value is None or not value.strip()


def find_missing(details):
    """Decide in code (not the LLM) which details are still missing, e.g. ["platform"]."""
    missing = []
    if _is_empty(details.get("platform")):
        missing.append("platform")
    if _is_empty(details.get("steps")) and _is_empty(details.get("error_message")):
        missing.append("steps_or_error")
    return missing


def shorten(text, limit):
    """Cut text to at most `limit` characters, at a word boundary when there is one."""
    if len(text) <= limit:
        return text
    # Look at one extra character: if it is a space, the last word inside the limit is complete.
    cut = text[:limit + 1]
    if " " in cut:
        return cut.rsplit(" ", 1)[0].rstrip()
    return text[:limit]  # one very long word: just cut it


EDITABLE_FIELDS = list(slack_ui.EDIT_TEXT_FIELDS) + ["priority"]  # what the Edit form may change in a draft


def edit_changes(submitted, draft):
    """Clean the values from the Edit form and keep only the fields the approver really changed."""
    changes = {}
    for field in EDITABLE_FIELDS:
        value = (submitted.get(field) or "").strip()
        if field not in ("summary", "priority") and not value:
            value = slack_ui.NOT_PROVIDED  # an emptied field means "unknown", like in the LLM's drafts
        # Compare with spaces trimmed on both sides: extra spaces around the LLM's text are not a change.
        if value != draft[field].strip():
            changes[field] = value
    return changes


def edit_errors(changes):
    """Check an approver's changes in code: {} if they are fine, else {field: error text}."""
    # app.py shows these errors in the Edit form; wait_for_approval checks again before anything changes.
    # Only changed fields are checked, so a long text the LLM wrote is kept even if it is over the limit.
    errors = {}
    for field, value in changes.items():
        if field == "priority":
            if value not in llm.PRIORITIES:
                errors[field] = slack_ui.priority_invalid_text()
        elif field == "summary":
            if not value:
                errors[field] = slack_ui.summary_empty_text()
            elif len(value) > config.SUMMARY_MAX_CHARS:
                errors[field] = slack_ui.field_too_long_text(config.SUMMARY_MAX_CHARS)
        elif len(value) > config.EDIT_FIELD_MAX_CHARS:
            errors[field] = slack_ui.field_too_long_text(config.EDIT_FIELD_MAX_CHARS)
    return errors


# --- Nodes: classify and the duplicate check ---

def classify(state):
    """LLM: decide whether the first message is a bug. If it is, thank the reporter."""
    result = llm.classify(state["messages"][0])
    logger.info("thread=%s classify: is_bug=%s reason=%s", state["thread_ts"], result.is_bug, result.reason)
    if not result.is_bug:
        return {"is_bug": False, "classify_reason": result.reason, "outcome": "not_bug"}
    slack_ui.post(state["channel"], state["thread_ts"], slack_ui.thanks_text(state["reporter_id"]))
    return {"is_bug": True, "classify_reason": result.reason}


def close_candidates(report, thread_ts):
    """Simple version (Phase 3): one vector search with the report text, keeping only the close issues."""
    close = []
    for candidate in search_index.search_similar(report, k=config.DUPLICATE_CANDIDATES):
        if candidate["distance"] < config.DUPLICATE_DISTANCE_CUTOFF:
            close.append(candidate)
    logger.info("thread=%s find_duplicate: close candidates %s", thread_ts,
                [(candidate["key"], round(candidate["distance"], 3)) for candidate in close])
    return close


def find_duplicate(state):
    """Gather candidate issues (simple search, or the agent's own searches); the LLM judges them; code checks the answer."""
    thread_ts = state["thread_ts"]
    report = state["messages"][0]
    # DEDUPE_MODE only changes how the candidates are gathered. The judge and the checks below are the same.
    if config.DEDUPE_MODE == "agent":
        candidates = agent.investigate(report, thread_ts)
    else:
        candidates = close_candidates(report, thread_ts)
    if not candidates:
        logger.info("thread=%s find_duplicate: no candidates, LLM judge not called", thread_ts)
        return {"duplicate": None}

    verdict = llm.judge_duplicate(report, candidates)
    if not verdict.is_duplicate:
        logger.info("thread=%s find_duplicate: not a duplicate (%s)", thread_ts, verdict.reason)
        return {"duplicate": None}
    # In agent mode every candidate came from a search result, so this also checks that the key was found.
    match = None
    for candidate in candidates:
        if candidate["key"] == verdict.duplicate_key:
            match = candidate
            break
    if match is None:
        # LLMs sometimes answer with a key that was not in the list. Never trust it.
        logger.warning("thread=%s find_duplicate: ignoring key %r, it was not a candidate", thread_ts, verdict.duplicate_key)
        return {"duplicate": None}
    logger.info("thread=%s find_duplicate: likely duplicate %s (%s)", thread_ts, match["key"], verdict.reason)
    return {"duplicate": {
        "key": match["key"],
        "summary": match["summary"],
        "status": match["status"],
        "url": jira_client.issue_url(match["key"]),
    }}


def ask_if_duplicate(state):
    """Ask the reporter whether the likely duplicate is the same problem, with two buttons."""
    slack_ui.post(
        state["channel"],
        state["thread_ts"],
        slack_ui.duplicate_question_text(state["duplicate"]),
        buttons=slack_ui.duplicate_buttons(state["thread_ts"]),
    )
    return {"waiting_for": "duplicate_answer"}


def wait_duplicate_answer(state):
    """Pause until the reporter (or an approver) answers "same" or "different"."""
    answer = interrupt("duplicate_answer")  # first line, see wait_for_reply
    if answer not in ("same", "different"):
        raise ValueError(f"Unexpected duplicate answer: {answer!r}")
    logger.info("thread=%s wait_duplicate_answer: %s", state["thread_ts"], answer)
    return {"duplicate_answer": answer, "waiting_for": None}


def link_to_existing(state):
    """Jira write after a human click: comment on the existing issue, then tell the reporter."""
    duplicate = state["duplicate"]
    jira_client.add_comment(duplicate["key"], slack_ui.jira_comment_text(state))
    slack_ui.post(state["channel"], state["thread_ts"], slack_ui.linked_text(duplicate))
    logger.info("thread=%s link_to_existing: commented on %s", state["thread_ts"], duplicate["key"])
    return {"outcome": "duplicate"}


# --- Nodes: details and follow-up questions ---

def check_details(state):
    """LLM extracts the details from all messages; code decides what is still missing."""
    details = llm.extract_details(state["messages"]).model_dump()
    missing = find_missing(details)
    logger.info("thread=%s check_details: missing=%s", state["thread_ts"], missing)
    return {"details": details, "missing": missing}


def ask_questions(state):
    """Post one question per missing item, then mark that we are waiting for the reporter."""
    slack_ui.post(state["channel"], state["thread_ts"], slack_ui.questions_text(state["missing"]))
    questions_asked = state["questions_asked"] + 1
    logger.info("thread=%s ask_questions: round %s", state["thread_ts"], questions_asked)
    return {"questions_asked": questions_asked, "waiting_for": "reporter_reply"}


def wait_for_reply(state):
    """Pause until the reporter replies, then add the reply to the messages."""
    # interrupt() MUST be the first line: when the graph resumes, LangGraph runs this node again
    # from the top, so anything above it (like posting a message) would happen twice.
    reply = interrupt("reporter_reply")
    logger.info("thread=%s wait_for_reply: got a reply", state["thread_ts"])
    return {"messages": state["messages"] + [reply], "waiting_for": None}


# --- Nodes: draft, approval, Jira ---

def write_draft(state):
    """LLM writes the ticket draft; code shortens the summary if needed and adds the labels."""
    draft = llm.write_draft(state["messages"]).model_dump()
    draft["summary"] = shorten(draft["summary"], config.SUMMARY_MAX_CHARS)
    draft["labels"] = ["triagebot"]
    if state["missing"]:
        draft["labels"].append("needs-more-info")
    logger.info("thread=%s write_draft: priority=%s labels=%s", state["thread_ts"], draft["priority"], draft["labels"])
    return {"draft": draft}


def send_for_approval(state):
    """Post the approval card to #bug-approvals and tell the reporter; then we wait for an approver."""
    card_ts = slack_ui.post(
        config.APPROVAL_CHANNEL_ID,
        None,  # a new message in the approvals channel, not a thread reply
        slack_ui.approval_card_text(state),
        buttons=slack_ui.approval_buttons(state["thread_ts"]),
    )
    slack_ui.post(state["channel"], state["thread_ts"], slack_ui.sent_for_approval_text())
    logger.info("thread=%s send_for_approval: card posted", state["thread_ts"])
    return {"approval_msg_ts": card_ts, "waiting_for": "approval"}


def wait_for_approval(state):
    """Pause until an approver decides: approve, reject, or edit ({"decision": "edit", "by", "changes": {field: value}})."""
    decision = interrupt("approval")  # first line, see wait_for_reply
    if not isinstance(decision, dict) or decision.get("decision") not in ("approve", "reject", "edit"):
        raise ValueError(f"Unexpected approval decision: {decision!r}")
    if decision["decision"] == "edit":
        # app.py already checked; this is a safety net: only editable fields, and only valid values.
        changes = decision.get("changes")
        if not isinstance(changes, dict) or not changes or set(changes) - set(EDITABLE_FIELDS) or edit_errors(changes):
            raise ValueError(f"Invalid edit: {decision!r}")
    logger.info("thread=%s wait_for_approval: %s by %s", state["thread_ts"], decision["decision"], decision["by"])
    return {"decision": decision, "waiting_for": None}


def apply_edit(state):
    """Put the approver's changes into the draft and update the card; then wait for a decision again."""
    edit = state["decision"]
    draft = dict(state["draft"])  # a copy: never change the saved state in place
    if "priority" in edit["changes"]:
        # The LLM's reason no longer fits the new priority, so code replaces it.
        draft["priority_reason"] = slack_ui.priority_changed_reason(draft["priority"])
    draft.update(edit["changes"])  # labels and the other fields stay as they are
    edited = {**state, "draft": draft, "edited_by": edit["by"]}  # the state as it will be, to build the card
    slack_ui.update(
        config.APPROVAL_CHANNEL_ID,
        state["approval_msg_ts"],
        slack_ui.approval_card_text(edited),
        buttons=slack_ui.approval_buttons(state["thread_ts"]),  # keep the buttons: the decision is still open
    )
    logger.info("thread=%s apply_edit: by %s, changed %s", state["thread_ts"], edit["by"], sorted(edit["changes"]))
    return {"draft": draft, "edited_by": edit["by"], "waiting_for": "approval"}


def create_ticket(state):
    """Jira write after a human click: create the issue, and nothing else, so jira_key is saved right away."""
    if state["jira_key"]:
        # Double-create guard: this report already has a ticket.
        logger.info("thread=%s create_ticket: %s already exists, not creating again", state["thread_ts"], state["jira_key"])
        return {}
    draft = state["draft"]
    key = jira_client.create_issue(
        draft["summary"], slack_ui.jira_description_text(state), draft["priority"], draft["labels"]
    )
    logger.info("thread=%s create_ticket: created %s", state["thread_ts"], key)
    return {"jira_key": key}


def announce_ticket(state):
    """Add the new issue to the search index, tell the reporter, and update the approval card."""
    key = state["jira_key"]
    issue = jira_client.get_issue(key)  # read back the real summary, description and status
    search_index.add_issue(key, issue["summary"], issue["description"], issue["status"])
    slack_ui.post(state["channel"], state["thread_ts"], slack_ui.created_text(key, jira_client.issue_url(key)))
    card = slack_ui.card_created_text(slack_ui.approval_card_text(state), key, state["decision"]["by"])
    slack_ui.update(config.APPROVAL_CHANNEL_ID, state["approval_msg_ts"], card)
    logger.info("thread=%s announce_ticket: %s indexed and announced", state["thread_ts"], key)
    return {"outcome": "created"}


def reject(state):
    """Tell the reporter the team won't create a ticket, and update the approval card."""
    approver_id = state["decision"]["by"]
    slack_ui.post(state["channel"], state["thread_ts"], slack_ui.rejected_text(approver_id))
    card = slack_ui.card_rejected_text(slack_ui.approval_card_text(state), approver_id)
    slack_ui.update(config.APPROVAL_CHANNEL_ID, state["approval_msg_ts"], card)
    logger.info("thread=%s reject: rejected by %s", state["thread_ts"], approver_id)
    return {"outcome": "rejected"}


# --- Routing functions: they look at the state and return the name of the next node ---

def route_after_classify(state):
    """Bugs go on to the duplicate check; anything else ends here and the bot stays silent."""
    if state["is_bug"]:
        return "find_duplicate"
    return END


def route_after_find_duplicate(state):
    """Ask the reporter about a likely duplicate; otherwise go on to the details check."""
    if state["duplicate"]:
        return "ask_if_duplicate"
    return "check_details"


def route_after_duplicate_answer(state):
    """"Same" links the report to the existing issue; "different" continues as a new bug."""
    if state["duplicate_answer"] == "same":
        return "link_to_existing"
    return "check_details"


def route_after_check_details(state):
    """Ask questions if something is missing and rounds are left; otherwise write the draft."""
    if state["missing"] and state["questions_asked"] < config.MAX_QUESTION_ROUNDS:
        return "ask_questions"
    return "write_draft"


def route_after_approval(state):
    """Approve creates the ticket; edit changes the draft and waits again; reject ends without touching Jira."""
    if state["decision"]["decision"] == "approve":
        return "create_ticket"
    if state["decision"]["decision"] == "edit":
        return "apply_edit"
    return "reject"


# --- Building the graph ---

def open_checkpointer():
    """Open the SQLite checkpointer that saves every thread's state in config.DB_PATH."""
    folder = os.path.dirname(config.DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)  # sqlite3 can't create the data/ folder by itself
    # check_same_thread=False: Slack Bolt (Phase 4) runs our code in several threads.
    connection = sqlite3.connect(config.DB_PATH, check_same_thread=False)
    return SqliteSaver(connection)


def build_graph(checkpointer):
    """Wire the nodes and edges together and compile the graph with the given checkpointer."""
    builder = StateGraph(TriageState)
    for name, node in [
        ("classify", classify),
        ("find_duplicate", find_duplicate),
        ("ask_if_duplicate", ask_if_duplicate),
        ("wait_duplicate_answer", wait_duplicate_answer),
        ("link_to_existing", link_to_existing),
        ("check_details", check_details),
        ("ask_questions", ask_questions),
        ("wait_for_reply", wait_for_reply),
        ("write_draft", write_draft),
        ("send_for_approval", send_for_approval),
        ("wait_for_approval", wait_for_approval),
        ("apply_edit", apply_edit),
        ("create_ticket", create_ticket),
        ("announce_ticket", announce_ticket),
        ("reject", reject),
    ]:
        builder.add_node(name, node)

    # Conditional edges: the routing function picks the next node; the list names the possible targets.
    builder.add_edge(START, "classify")
    builder.add_conditional_edges("classify", route_after_classify, ["find_duplicate", END])
    builder.add_conditional_edges("find_duplicate", route_after_find_duplicate, ["ask_if_duplicate", "check_details"])
    builder.add_edge("ask_if_duplicate", "wait_duplicate_answer")
    builder.add_conditional_edges("wait_duplicate_answer", route_after_duplicate_answer, ["link_to_existing", "check_details"])
    builder.add_edge("link_to_existing", END)
    builder.add_conditional_edges("check_details", route_after_check_details, ["ask_questions", "write_draft"])
    builder.add_edge("ask_questions", "wait_for_reply")
    builder.add_edge("wait_for_reply", "check_details")
    builder.add_edge("write_draft", "send_for_approval")
    builder.add_edge("send_for_approval", "wait_for_approval")
    builder.add_conditional_edges("wait_for_approval", route_after_approval, ["create_ticket", "apply_edit", "reject"])
    builder.add_edge("apply_edit", "wait_for_approval")  # after an edit, the same card waits for a decision again
    builder.add_edge("create_ticket", "announce_ticket")
    builder.add_edge("announce_ticket", END)
    builder.add_edge("reject", END)
    return builder.compile(checkpointer=checkpointer)
