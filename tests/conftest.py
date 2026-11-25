"""Shared test setup: fake settings, a safety net against real services, fakes, and message recorders."""

import os

# Fake values for every required .env key. pytest runs this file BEFORE any test imports config.py,
# and load_dotenv() never overwrites variables that already exist, so tests never see real secrets.
FAKE_SETTINGS = {
    "SLACK_BOT_TOKEN": "xoxb-test",
    "SLACK_APP_TOKEN": "xapp-test",
    "BUGS_CHANNEL_ID": "C_BUGS",
    "APPROVAL_CHANNEL_ID": "C_APPROVALS",
    "APPROVER_USER_IDS": "U_APPROVER",
    "JIRA_BASE_URL": "https://example.atlassian.net",
    "JIRA_EMAIL": "test@example.com",
    "JIRA_API_TOKEN": "jira-test-token",
    "JIRA_PROJECT_KEY": "TEST",
    "GOOGLE_API_KEY": "fake-google-key",
    "GOOGLE_API_KEYS": "fake-google-key",  # pinned, so the real keys in .env never reach the tests
    "LLM_MODEL": "gemini-test",
    "LANGSMITH_TRACING": "false",  # never send test runs to LangSmith
    # Retries: keep the real number of tries, but never actually wait during tests.
    "RETRY_ATTEMPTS": "3",
    "RETRY_INITIAL_WAIT_SECONDS": "0",
    "RETRY_MAX_WAIT_SECONDS": "0",
    "RETRY_MAX_TOTAL_SECONDS": "30",
    # Pinned, so a DEDUPE_MODE=agent in your real .env can't change the tests. Agent tests switch it themselves.
    "DEDUPE_MODE": "simple",
    "MAX_TOOL_CALLS": "3",
}
for name, value in FAKE_SETTINGS.items():
    os.environ[name] = value

# These imports must come after the fake settings above, because they import config.py.
import httpx  # noqa: E402
import pytest  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402

from triagebot import config  # noqa: E402
from triagebot.services import jira_client  # noqa: E402
from triagebot.services import llm  # noqa: E402
from triagebot.services import search_index  # noqa: E402
from triagebot.services import slack_ui  # noqa: E402
from triagebot.workflow import graph  # noqa: E402

NO_DETAILS = llm.BugDetails(platform=None, error_message=None, steps=None, expected=None, actual=None)
FULL_DETAILS = llm.BugDetails(
    platform="Android 14",
    error_message="Error 401",
    steps="Type password, tap Log in",
    expected="Logged in",
    actual="Error 401",
)
DRAFT = llm.TicketDraft(
    summary="Login fails with 401 on Android 14 after password entry",
    description="Logging in on Android fails with error 401.",
    steps_to_reproduce="Type password, tap Log in",
    expected="Logged in",
    actual="Error 401",
    environment="Android 14",
    priority="High",
    priority_reason="Core feature broken with no workaround.",
)


@pytest.fixture(autouse=True)
def block_real_services(monkeypatch):
    """Safety net for EVERY test: a real Gemini, Jira, Chroma or Slack call fails loudly instead of running."""

    def refuse(*args, **kwargs):
        """Stand-in for a real service; tests must use fakes instead."""
        raise AssertionError("A test tried to use a real service (Gemini, Jira or Chroma). Use a fake.")

    # Blocked at the lowest level (the model class, the HTTP client), so the retry code above it
    # still runs in tests. A retry test replaces these with its own fake Gemini or fake Jira.
    monkeypatch.setattr(llm, "ChatGoogleGenerativeAI", refuse)
    monkeypatch.setattr(
        jira_client, "_http", httpx.Client(base_url=config.JIRA_BASE_URL, transport=httpx.MockTransport(refuse))
    )
    monkeypatch.setattr(search_index, "_collection", refuse)
    monkeypatch.setattr(slack_ui, "_client", None)  # print mode: never real Slack


@pytest.fixture
def fake(monkeypatch):
    """Fake LLM, search index and Jira. A test steers them by changing this dict before running the graph."""
    fake = {
        # What the fakes answer:
        "is_bug": True,
        "details": [FULL_DETAILS],  # extract_details answers in this order; the last one repeats
        "candidates": [],           # what search_similar returns
        "text_results": [],         # what jira_client.search_text returns (or an error to raise)
        "verdict": None,            # what judge_duplicate returns (a DuplicateVerdict)
        "draft": DRAFT,
        # agent_step answers in this order; the last one repeats. Default: the agent stops at once.
        "agent_replies": [AIMessage(content="No similar issue found.")],
        # What the fakes record:
        "calls": {"classify": 0, "judge_duplicate": 0, "extract_details": 0, "write_draft": 0, "agent_step": 0},
        "judged": None,             # the candidates the last judge_duplicate call got
        "searches": [],             # ("similar" | "text", query) for each search that really ran
        "agent_inputs": [],         # a copy of the messages each agent_step call got
        "comments": [],             # (key, text) for each add_comment
        "created": [],              # the arguments of each create_issue
        "indexed": [],              # (key, status) for each search_index.add_issue
    }

    def fake_classify(text):
        """Fake classify: gives the answer chosen by the test."""
        fake["calls"]["classify"] += 1
        return llm.Classification(is_bug=fake["is_bug"], reason="fake reason")

    def fake_judge_duplicate(report_text, candidates):
        """Fake judge_duplicate: gives the verdict chosen by the test."""
        fake["calls"]["judge_duplicate"] += 1
        fake["judged"] = candidates
        return fake["verdict"]

    def fake_extract_details(messages):
        """Fake extract_details: returns the next prepared BugDetails."""
        fake["calls"]["extract_details"] += 1
        answers = fake["details"]
        return answers[min(fake["calls"]["extract_details"], len(answers)) - 1]

    def fake_write_draft(messages):
        """Fake write_draft: returns the prepared draft."""
        fake["calls"]["write_draft"] += 1
        return fake["draft"]

    def fake_agent_step(messages):
        """Fake agent_step: remembers what it was sent and returns the next prepared reply."""
        fake["calls"]["agent_step"] += 1
        fake["agent_inputs"].append(list(messages))  # a copy: the agent keeps adding to its own list
        answers = fake["agent_replies"]
        return answers[min(fake["calls"]["agent_step"], len(answers)) - 1]

    def fake_search_similar(text, k=5):
        """Fake search_similar: remembers the query and returns the prepared candidates."""
        fake["searches"].append(("similar", text))
        return fake["candidates"]

    def fake_search_text(text, max_results=None):
        """Fake Jira keyword search: remembers the query and returns the prepared results (or raises them)."""
        fake["searches"].append(("text", text))
        if isinstance(fake["text_results"], Exception):
            raise fake["text_results"]
        return fake["text_results"]

    def fake_add_comment(key, text):
        """Fake add_comment: remembers the comment."""
        fake["comments"].append((key, text))

    def fake_create_issue(summary, description, priority, labels):
        """Fake create_issue: remembers the arguments and returns a new key."""
        fake["created"].append({"summary": summary, "description": description, "priority": priority, "labels": labels})
        return f"TEST-{100 + len(fake['created'])}"

    def fake_get_issue(key):
        """Fake get_issue: the issue as Jira would return it right after creation."""
        return {"key": key, "summary": fake["draft"].summary, "description": "desc", "status": "To Do"}

    def fake_add_issue(key, summary, description, status):
        """Fake search_index.add_issue: remembers what was indexed."""
        fake["indexed"].append((key, status))

    monkeypatch.setattr(llm, "classify", fake_classify)
    monkeypatch.setattr(llm, "judge_duplicate", fake_judge_duplicate)
    monkeypatch.setattr(llm, "extract_details", fake_extract_details)
    monkeypatch.setattr(llm, "write_draft", fake_write_draft)
    monkeypatch.setattr(llm, "agent_step", fake_agent_step)
    monkeypatch.setattr(search_index, "search_similar", fake_search_similar)
    monkeypatch.setattr(jira_client, "search_text", fake_search_text)
    monkeypatch.setattr(search_index, "add_issue", fake_add_issue)
    monkeypatch.setattr(jira_client, "add_comment", fake_add_comment)
    monkeypatch.setattr(jira_client, "create_issue", fake_create_issue)
    monkeypatch.setattr(jira_client, "get_issue", fake_get_issue)
    return fake


@pytest.fixture
def posts(monkeypatch):
    """Replace slack_ui.post with a recorder; the test gets the list of posted messages."""
    recorded = []

    def fake_post(channel, thread_ts, text, buttons=None):
        """Remember the message instead of printing it, and return a fake ts like Slack does."""
        recorded.append({"channel": channel, "thread_ts": thread_ts, "text": text, "buttons": buttons})
        return f"ts-{len(recorded)}"

    monkeypatch.setattr(slack_ui, "post", fake_post)
    return recorded


@pytest.fixture
def updates(monkeypatch):
    """Replace slack_ui.update with a recorder; the test gets the list of edited messages."""
    recorded = []

    def fake_update(channel, ts, text, buttons=None):
        """Remember the edit instead of printing it."""
        recorded.append({"channel": channel, "ts": ts, "text": text, "buttons": buttons})

    monkeypatch.setattr(slack_ui, "update", fake_update)
    return recorded


@pytest.fixture
def triage():
    """A fresh graph that keeps its checkpoints in memory, so tests never touch data/triage.db."""
    return graph.build_graph(InMemorySaver())
