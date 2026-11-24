"""Phase 6 tests: the duplicate investigator (DEDUPE_MODE=agent), with a fake LLM, fake searches and fake Jira."""

import json

import httpx
from langchain_core.messages import AIMessage, ToolMessage

from triagebot import config
from triagebot.services import jira_client
from triagebot.services import llm
from triagebot.workflow import agent
from triagebot.workflow import graph

THREAD_TS = "1700000000.000006"
RUN_CONFIG = {"configurable": {"thread_id": THREAD_TS}}
REPORTER = "U_REPORTER"
REPORT = "Paying for my order fails, the app says PAY-4002"

PAY_ISSUE = {
    "key": "PROJ-3",
    "summary": "Checkout rejects valid credit cards with 'Card declined' (code PAY-4002)",
    "description": "Customers see 'Card declined (PAY-4002)' although their bank shows nothing.",
    "status": "To Do",
}
OTHER_ISSUE = {
    "key": "PROJ-4",
    "summary": "Payment fails at checkout even though the card works on other websites",
    "description": "The payment step fails for some cards.",
    "status": "To Do",
    "distance": 0.7,  # the vector search adds a distance; the judge never sees it
}


def tool_call(name, query, call_id):
    """One tool call, as it appears in a Gemini reply (AIMessage.tool_calls)."""
    return {"name": name, "args": {"query": query}, "id": call_id}


def asks_for(*calls):
    """A fake agent reply that asks for these tool calls."""
    return AIMessage(content="", tool_calls=list(calls))


DONE = AIMessage(content="PROJ-3 looks like the same problem.")  # a reply without tool calls: the agent stops


def test_tool_cap(fake, monkeypatch):
    """An agent that always asks for more searches is stopped by code at MAX_TOOL_CALLS."""
    monkeypatch.setattr(config, "MAX_TOOL_CALLS", 3)
    # Every reply asks for 2 searches, forever.
    fake["agent_replies"] = [asks_for(
        tool_call("search_similar_issues", "card declined", "a"),
        tool_call("search_jira_text", "PAY-4002", "b"),
    )]

    agent.investigate(REPORT, THREAD_TS)

    assert len(fake["searches"]) == 3  # 2 from the first reply, 1 of 2 from the second: never more than the cap
    assert fake["calls"]["agent_step"] == 2  # no third LLM call once the budget is used up


def test_agent_finds_duplicate(fake, posts, triage, monkeypatch):
    """In agent mode, a duplicate found only by the error code reaches the judge and the reporter is asked."""
    monkeypatch.setattr(config, "DEDUPE_MODE", "agent")
    fake["candidates"] = [OTHER_ISSUE]  # the vector search finds a payment issue, but not the right one
    fake["text_results"] = [PAY_ISSUE]  # the keyword search for the error code finds the right one
    fake["agent_replies"] = [
        asks_for(tool_call("search_similar_issues", "payment fails", "a")),
        asks_for(tool_call("search_jira_text", "PAY-4002", "b")),
        DONE,
    ]
    fake["verdict"] = llm.DuplicateVerdict(is_duplicate=True, duplicate_key="PROJ-3", reason="same error code")

    triage.invoke(graph.new_state(config.BUGS_CHANNEL_ID, THREAD_TS, REPORTER, REPORT), RUN_CONFIG)
    state = triage.get_state(RUN_CONFIG).values

    assert state["waiting_for"] == "duplicate_answer"
    assert state["duplicate"]["key"] == "PROJ-3"
    assert fake["searches"] == [("similar", "payment fails"), ("text", "PAY-4002")]
    assert fake["calls"]["agent_step"] == 3
    # The judge got every issue the agent found, in order, without the search distance.
    assert [issue["key"] for issue in fake["judged"]] == ["PROJ-4", "PROJ-3"]
    assert "distance" not in fake["judged"][0]
    # The second request ended with the answer to the first tool call (Gemini's last-message rule).
    last_message = fake["agent_inputs"][1][-1]
    assert isinstance(last_message, ToolMessage)
    assert last_message.tool_call_id == "a"
    assert "PROJ-4 | Payment fails at checkout" in last_message.content


def test_agent_invented_key_ignored(fake, posts, triage, monkeypatch):
    """If the judge answers with a key no search returned, it is ignored: no duplicate question."""
    monkeypatch.setattr(config, "DEDUPE_MODE", "agent")
    fake["text_results"] = [PAY_ISSUE]
    fake["agent_replies"] = [asks_for(tool_call("search_jira_text", "PAY-4002", "a")), DONE]
    fake["verdict"] = llm.DuplicateVerdict(is_duplicate=True, duplicate_key="PROJ-99", reason="made up")

    triage.invoke(graph.new_state(config.BUGS_CHANNEL_ID, THREAD_TS, REPORTER, REPORT), RUN_CONFIG)
    state = triage.get_state(RUN_CONFIG).values

    assert state["duplicate"] is None
    assert state["waiting_for"] == "approval"  # full details (fake default), so straight to the card
    assert not any(post["buttons"] and post["buttons"][0]["action_id"] == "dup_same" for post in posts)


def test_agent_bad_tool_calls(fake, monkeypatch):
    """An unknown tool or an empty query runs no search, tells the agent why, and still counts toward the cap."""
    monkeypatch.setattr(config, "MAX_TOOL_CALLS", 3)
    fake["agent_replies"] = [
        asks_for(tool_call("delete_issue", "PROJ-3", "a"), tool_call("search_jira_text", "   ", "b")),
        asks_for(tool_call("search_jira_text", "PAY-4002", "c"), tool_call("search_jira_text", "checkout", "d")),
        DONE,
    ]

    found = agent.investigate(REPORT, THREAD_TS)

    # The 2 bad calls used 2 of the 3 searches, so only "c" ran and "d" was skipped.
    assert fake["searches"] == [("text", "PAY-4002")]
    assert fake["calls"]["agent_step"] == 2
    assert found == []  # fake search_text found nothing
    unknown_tool, empty_query = fake["agent_inputs"][1][-2:]
    assert "no tool called 'delete_issue'" in unknown_tool.content
    assert "query was empty" in empty_query.content


def test_agent_jira_search_fails(fake, monkeypatch):
    """If Jira's search fails (after its retries), the agent is told and can still use the vector search."""
    fake["text_results"] = httpx.ConnectError("Jira can't be reached")
    fake["candidates"] = [dict(PAY_ISSUE, distance=0.4)]
    fake["agent_replies"] = [
        asks_for(tool_call("search_jira_text", "PAY-4002", "a")),
        asks_for(tool_call("search_similar_issues", "card declined", "b")),
        DONE,
    ]

    found = agent.investigate(REPORT, THREAD_TS)

    assert "search failed" in fake["agent_inputs"][1][-1].content
    assert [issue["key"] for issue in found] == ["PROJ-3"]


def test_search_text_max_results(monkeypatch):
    """With max_results, Jira is asked for that many issues and no second page is fetched."""
    bodies = []

    def handler(request):
        """A fake Jira that always says there is another page."""
        bodies.append(json.loads(request.content))
        raw_issue = {"key": "PROJ-3", "fields": {"summary": "Card declined", "description": None, "status": {"name": "To Do"}}}
        return httpx.Response(200, json={"issues": [raw_issue], "nextPageToken": "page-2"})

    client = httpx.Client(base_url=config.JIRA_BASE_URL, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(jira_client, "_http", client)

    issues = jira_client.search_text("PAY-4002", max_results=5)

    assert len(bodies) == 1  # stopped after the first page
    assert bodies[0]["maxResults"] == 5
    assert [issue["key"] for issue in issues] == ["PROJ-3"]
