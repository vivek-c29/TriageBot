"""Phase 3 tests: the duplicate check and the approval step, with fake LLM, search index and Jira."""

from langgraph.types import Command

from triagebot import config
from triagebot.services import llm
from triagebot.services import slack_ui
from triagebot.workflow import graph

THREAD_TS = "1700000000.000002"
RUN_CONFIG = {"configurable": {"thread_id": THREAD_TS}}
REPORTER = "U_REPORTER"
APPROVE = {"decision": "approve", "by": "U_APPROVER"}
REJECT = {"decision": "reject", "by": "U_APPROVER"}

CLOSE_CANDIDATE = {
    "key": "PROJ-1",
    "summary": "Login fails with error 401 on Android after entering password",
    "description": "After entering a correct password the app shows Error 401.",
    "status": "To Do",
    "distance": 0.3,
}
FAR_CANDIDATE = {
    "key": "PROJ-20",
    "summary": "Text is unreadable in dark mode on the Settings page",
    "description": "Labels are dark grey on black.",
    "status": "To Do",
    "distance": 0.9,  # above DUPLICATE_DISTANCE_CUTOFF
}


def start(triage, text):
    """Start a new run for THREAD_TS and return the saved state."""
    triage.invoke(graph.new_state("C_BUGS", THREAD_TS, REPORTER, text), RUN_CONFIG)
    return triage.get_state(RUN_CONFIG).values


def resume(triage, value):
    """Resume the paused run with an answer (reply, duplicate answer or decision) and return the saved state."""
    triage.invoke(Command(resume=value), RUN_CONFIG)
    return triage.get_state(RUN_CONFIG).values


def texts_of(posts):
    """Just the texts of the recorded posts."""
    return [post["text"] for post in posts]


def test_duplicate_same(fake, posts, triage):
    """'Yes, same bug' adds one comment to the existing issue and never creates a ticket."""
    fake["candidates"] = [CLOSE_CANDIDATE]
    fake["verdict"] = llm.DuplicateVerdict(is_duplicate=True, duplicate_key="PROJ-1", reason="same symptom")

    state = start(triage, "The Android app says 401 when I log in")
    assert state["waiting_for"] == "duplicate_answer"
    assert state["duplicate"]["key"] == "PROJ-1"
    question = [post for post in posts if post["buttons"]]
    assert len(question) == 1  # the duplicate question was posted once
    assert [button["action_id"] for button in question[0]["buttons"]] == ["dup_same", "dup_different"]
    assert all(button["value"] == THREAD_TS for button in question[0]["buttons"])

    state = resume(triage, "same")
    assert state["outcome"] == "duplicate"
    assert len(fake["comments"]) == 1
    key, comment = fake["comments"][0]
    assert key == "PROJ-1"
    assert REPORTER in comment
    assert fake["created"] == []
    assert fake["calls"]["extract_details"] == 0  # no details check for a confirmed duplicate
    assert slack_ui.linked_text(state["duplicate"]) in texts_of(posts)
    assert len([post for post in posts if post["buttons"]]) == 1  # still posted only once after the resume
    assert triage.get_state(RUN_CONFIG).next == ()


def test_duplicate_different(fake, posts, triage):
    """'No, different' continues to the details check, and nothing is written to Jira."""
    fake["candidates"] = [CLOSE_CANDIDATE]
    fake["verdict"] = llm.DuplicateVerdict(is_duplicate=True, duplicate_key="PROJ-1", reason="same symptom")

    start(triage, "The Android app says 401 when I log in")
    state = resume(triage, "different")

    assert state["duplicate_answer"] == "different"
    assert fake["calls"]["extract_details"] == 1
    assert state["waiting_for"] == "approval"  # full details, so straight to the draft and the approval card
    assert fake["comments"] == []
    assert fake["created"] == []


def test_invented_key_ignored(fake, posts, triage):
    """A key that wasn't one of the candidates is treated as 'no duplicate'."""
    fake["candidates"] = [CLOSE_CANDIDATE]
    fake["verdict"] = llm.DuplicateVerdict(is_duplicate=True, duplicate_key="PROJ-999", reason="invented")

    state = start(triage, "The Android app says 401 when I log in")

    assert fake["calls"]["judge_duplicate"] == 1
    assert state["duplicate"] is None
    assert fake["calls"]["extract_details"] == 1  # went on to check_details
    assert all(post["buttons"] is None or post["channel"] == config.APPROVAL_CHANNEL_ID for post in posts)


def test_no_close_candidates_skips_llm(fake, posts, triage):
    """When every candidate is above the distance cutoff, the LLM judge is not called at all."""
    fake["candidates"] = [FAR_CANDIDATE]

    state = start(triage, "Checkout button is grey")

    assert fake["calls"]["judge_duplicate"] == 0
    assert state["duplicate"] is None
    assert state["waiting_for"] == "approval"


def test_approve_creates_once(fake, posts, updates, triage):
    """Approve creates exactly one ticket, even if the approval arrives twice."""
    state = start(triage, "The Android app says 401 when I log in")
    assert state["waiting_for"] == "approval"
    cards = [post for post in posts if post["channel"] == config.APPROVAL_CHANNEL_ID]
    assert len(cards) == 1
    assert [button["action_id"] for button in cards[0]["buttons"]] == ["approve", "edit", "reject"]
    assert state["approval_msg_ts"] == "ts-" + str(posts.index(cards[0]) + 1)

    state = resume(triage, APPROVE)
    assert len(fake["created"]) == 1
    assert fake["created"][0]["priority"] == "High"
    assert fake["created"][0]["labels"] == ["triagebot"]
    assert state["jira_key"] == "TEST-101"
    assert state["outcome"] == "created"
    assert fake["indexed"] == [("TEST-101", "To Do")]
    assert len(updates) == 1
    assert updates[0]["ts"] == state["approval_msg_ts"]
    assert updates[0]["text"].endswith("✅ Created TEST-101 · approved by <@U_APPROVER>")

    resume(triage, APPROVE)  # a second approval for the same report
    assert len(fake["created"]) == 1

    # The guard inside create_ticket: if the node ever runs again with jira_key set, it creates nothing.
    assert graph.create_ticket(triage.get_state(RUN_CONFIG).values) == {}
    assert len(fake["created"]) == 1
    assert len([post for post in posts if post["channel"] == config.APPROVAL_CHANNEL_ID]) == 1  # card posted once


def test_reject(fake, posts, updates, triage):
    """Reject never touches Jira, tells the reporter, and marks the card as rejected."""
    start(triage, "The Android app says 401 when I log in")
    state = resume(triage, REJECT)

    assert fake["created"] == []
    assert state["outcome"] == "rejected"
    assert slack_ui.rejected_text("U_APPROVER") in texts_of(posts)
    assert len(updates) == 1
    assert updates[0]["text"].endswith("❌ Rejected by <@U_APPROVER>")
    assert triage.get_state(RUN_CONFIG).next == ()
