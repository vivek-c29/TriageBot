"""Phase 2 tests: classify, follow-up questions and the draft (with fakes), and the plain-code helpers."""

from langgraph.types import Command

from triagebot import config
from triagebot.services import slack_ui
from triagebot.workflow import graph
from conftest import FULL_DETAILS, NO_DETAILS

THREAD_TS = "1700000000.000001"
RUN_CONFIG = {"configurable": {"thread_id": THREAD_TS}}
REPORTER = "U_REPORTER"


def start(triage, text):
    """Start a new run for THREAD_TS and return the saved state."""
    triage.invoke(graph.new_state("C_BUGS", THREAD_TS, REPORTER, text), RUN_CONFIG)
    return triage.get_state(RUN_CONFIG).values


def reply(triage, text):
    """Resume the paused run with the reporter's reply and return the saved state."""
    triage.invoke(Command(resume=text), RUN_CONFIG)
    return triage.get_state(RUN_CONFIG).values


def test_not_a_bug(fake, posts, triage):
    """A message that isn't a bug ends the graph, and the bot posts nothing."""
    fake["is_bug"] = False

    state = start(triage, "thanks, it works now")

    assert state["outcome"] == "not_bug"
    assert posts == []
    assert fake["calls"]["extract_details"] == 0
    assert fake["calls"]["write_draft"] == 0
    assert triage.get_state(RUN_CONFIG).next == ()  # nothing left to run: the graph ended


def test_missing_info_then_reply(fake, posts, triage):
    """Missing details pause the graph for a reply; after the reply it drafts and waits for approval."""
    fake["details"] = [NO_DETAILS, FULL_DETAILS]

    state = start(triage, "login not working")
    assert state["waiting_for"] == "reporter_reply"
    assert state["missing"] == ["platform", "steps_or_error"]
    assert state["draft"] == {}

    state = reply(triage, "Android 14, I get error 401 after typing password")
    assert state["messages"] == ["login not working", "Android 14, I get error 401 after typing password"]
    assert state["missing"] == []
    assert state["draft"]["summary"] == fake["draft"].summary
    assert state["draft"]["labels"] == ["triagebot"]
    assert state["waiting_for"] == "approval"  # Phase 3: the draft now goes to the approvers


def test_two_useless_replies(fake, posts, triage):
    """Replies that never add the details stop after MAX_QUESTION_ROUNDS, with needs-more-info."""
    fake["details"] = [NO_DETAILS]  # the details never improve

    start(triage, "login not working")
    for _ in range(config.MAX_QUESTION_ROUNDS):
        reply(triage, "idk")
    state = triage.get_state(RUN_CONFIG).values

    assert state["questions_asked"] == config.MAX_QUESTION_ROUNDS
    assert state["draft"]["labels"] == ["triagebot", "needs-more-info"]
    assert fake["calls"]["extract_details"] == config.MAX_QUESTION_ROUNDS + 1  # once at the start, once per reply
    assert state["waiting_for"] == "approval"
    card = [post["text"] for post in posts if post["channel"] == config.APPROVAL_CHANNEL_ID]
    assert "⚠️ Needs more info" in card[0]


def test_questions_posted_once(fake, posts, triage):
    """Each round's questions are posted exactly once, even though resuming re-runs the waiting node."""
    fake["details"] = [NO_DETAILS]

    start(triage, "login not working")
    for _ in range(config.MAX_QUESTION_ROUNDS):
        reply(triage, "idk")

    texts = [post["text"] for post in posts]
    assert texts.count(slack_ui.thanks_text(REPORTER)) == 1
    assert texts.count(slack_ui.questions_text(["platform", "steps_or_error"])) == config.MAX_QUESTION_ROUNDS
    assert texts.count(slack_ui.sent_for_approval_text()) == 1
    # thanks + each round's questions + approval card + "I drafted a ticket": nothing else was posted
    assert len(posts) == 1 + config.MAX_QUESTION_ROUNDS + 2


def test_find_missing():
    """Code decides what is missing: platform, and steps_or_error only when both are unknown."""
    assert graph.find_missing({"platform": None, "steps": None, "error_message": None}) == [
        "platform",
        "steps_or_error",
    ]
    assert graph.find_missing({"platform": "  ", "steps": "", "error_message": None}) == [
        "platform",
        "steps_or_error",
    ]
    assert graph.find_missing({"platform": "iOS 18", "steps": None, "error_message": "Error 401"}) == []
    assert graph.find_missing({"platform": "iOS 18", "steps": "Tap Log in", "error_message": None}) == []


def test_shorten():
    """Summaries are cut to the limit at a word boundary."""
    assert graph.shorten("Short summary", 80) == "Short summary"
    assert graph.shorten("Login fails on Android", 11) == "Login fails"  # word ends exactly at the limit
    assert graph.shorten("Login fails on Android", 13) == "Login fails"  # don't cut "on" in half
    assert graph.shorten("Supercalifragilistic", 5) == "Super"  # one long word: hard cut
    long_text = "Login fails with error 401 " * 5
    result = graph.shorten(long_text, config.SUMMARY_MAX_CHARS)
    assert len(result) <= config.SUMMARY_MAX_CHARS
    assert long_text.startswith(result)
    assert not result.endswith(" ")
