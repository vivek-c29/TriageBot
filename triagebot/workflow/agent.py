"""The duplicate investigator (Phase 6): the LLM chooses its own searches, with two read-only tools.

This is the only agentic step in TriageBot. The LLM decides which tool to use, what to search for and
when to stop. Code decides everything else: it runs the searches, enforces the MAX_TOOL_CALLS cap, and
hands every issue found to the same duplicate judge the simple version uses (see graph.find_duplicate).
"""

import logging

import httpx
from langchain_core.messages import ToolMessage

from triagebot import config
from triagebot.services import jira_client
from triagebot.services import llm
from triagebot.services import search_index

logger = logging.getLogger(__name__)


def run_search(name, query):
    """Run one read-only search the agent asked for and return the issues it found."""
    if name == "search_similar_issues":
        return search_index.search_similar(query, k=config.DUPLICATE_CANDIDATES)
    if name == "search_jira_text":
        return jira_client.search_text(query, max_results=config.DUPLICATE_CANDIDATES)
    raise ValueError(f"Unknown search tool: {name!r}")  # answer_tool_call checks the name before calling


def answer_tool_call(call, found, thread_ts, number):
    """Run one tool call (the number-th search), add the issues it found to `found`, and return the text for the agent."""
    name = call["name"]
    query = str(call["args"].get("query", "")).strip()
    where = f"thread={thread_ts} agent search {number}/{config.MAX_TOOL_CALLS}: {name}({query!r})"
    # The LLM can ask for anything, so check the request before running it. A bad request still used up
    # one search from the budget, and the agent is told what was wrong so it can do better.
    if name not in llm.SEARCH_TOOL_NAMES:
        logger.warning("%s -> not one of our tools", where)
        return f"Error: there is no tool called {name!r}. Use search_similar_issues or search_jira_text."
    if not query:
        logger.warning("%s -> empty query", where)
        return "Error: the query was empty. Give a few words to search for."
    try:
        issues = run_search(name, query)
    except httpx.HTTPError as error:
        # Only Jira can fail like this (after its retries gave up). The agent can still use the other tool.
        logger.warning("%s -> failed: %s", where, error)
        return "Error: this search failed (Jira answered with an error or can't be reached). Try search_similar_issues."
    for issue in issues:
        # Remember each issue once, without the search distance; the judge only needs these four fields.
        if issue["key"] not in found:
            found[issue["key"]] = {
                "key": issue["key"],
                "summary": issue["summary"],
                "description": issue["description"],
                "status": issue["status"],
            }
    logger.info("%s -> %s", where, [issue["key"] for issue in issues])
    return llm.search_results_block(issues)


def investigate(report, thread_ts):
    """Let the LLM search for issues like the report (at most MAX_TOOL_CALLS searches); return every issue found."""
    messages = llm.start_investigation(report)  # [instructions, <report>...</report>]
    found = {}  # key -> issue: every issue any search returned, each once, in the order they were found
    tool_calls_made = 0
    # The hard cap lives here, in code. The prompt mentions it too, but a prompt is only a request.
    while tool_calls_made < config.MAX_TOOL_CALLS:
        reply = llm.agent_step(messages)
        # Append the reply object itself, unchanged: Gemini needs its tool calls (and a hidden
        # "thought signature" inside it) back in the next request.
        messages.append(reply)
        if not reply.tool_calls:
            logger.info("thread=%s agent finished: %s", thread_ts, reply.text)
            break
        for call in reply.tool_calls:
            if tool_calls_made == config.MAX_TOOL_CALLS:
                # The cap was reached in the middle of a reply. The loop ends below, so these calls are
                # never sent back to Gemini without an answer.
                logger.info("thread=%s agent: cap of %s searches reached, skipping %s(%r)",
                            thread_ts, config.MAX_TOOL_CALLS, call["name"], call["args"].get("query"))
                continue
            tool_calls_made += 1
            text = answer_tool_call(call, found, thread_ts, tool_calls_made)
            # Every tool call gets exactly one answer, linked to it by its id.
            messages.append(ToolMessage(content=text, tool_call_id=call["id"], name=call["name"]))
    logger.info("thread=%s agent: %s of %s searches used, found %s",
                thread_ts, tool_calls_made, config.MAX_TOOL_CALLS, list(found))
    return list(found.values())
