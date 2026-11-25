"""Calls to Gemini. Each task function sends one prompt and gets back a Pydantic object (structured output).
The one exception is agent_step (Phase 6): it gives Gemini two read-only search tools and returns its reply.

Robustness: temporary errors (network trouble, rate limit, server error) are retried a few times by
tenacity, with one shared rule (_retry_temporary_errors). The Gemini library's own retries are turned off,
so there is one retry layer. With several API keys (config.GOOGLE_API_KEYS), a rate-limited call first
switches to the next key at once (_call_gemini); tenacity waits only when every key is rate-limited.
"""

import logging
import re
import threading
from typing import Literal

import httpx2
from langchain_core.exceptions import ModelAPIError, ModelRateLimitError
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel, Field
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_before_delay,
    wait_exponential_jitter,
)

from triagebot import config
from triagebot.services import prompts

logger = logging.getLogger(__name__)


# --- What the LLM must return. The Field descriptions are sent to Gemini as part of the schema. ---

class Classification(BaseModel):
    """Result of classify: is the message a bug?"""

    is_bug: bool = Field(description="True if the message reports something broken, wrong or crashing")
    reason: str = Field(description="One sentence explaining the decision")


class DuplicateVerdict(BaseModel):
    """Result of judge_duplicate: is the report the same problem as one of the candidates?"""

    is_duplicate: bool = Field(description="True only if one candidate is the same problem (same symptom, same feature)")
    duplicate_key: str | None = Field(description="Exact key of that candidate, e.g. PROJ-12; null if not a duplicate")
    reason: str = Field(description="One sentence explaining the decision")


class BugDetails(BaseModel):
    """Facts read from the report. None means the reporter did not say it."""

    platform: str | None = Field(description="Device, OS, browser or app version; null if not stated")
    error_message: str | None = Field(description="Exact error text or code; null if not stated")
    steps: str | None = Field(description="What the reporter did before the problem; null if not stated")
    expected: str | None = Field(description="What the reporter expected to happen; null if not stated")
    actual: str | None = Field(description="What actually happened; null if not stated")


# Jira's priorities, highest first. The draft (below) and the Edit modal (slack_ui.py) both use this list.
PRIORITIES = ("Highest", "High", "Medium", "Low")


class TicketDraft(BaseModel):
    """A Jira ticket draft. Code adds the labels afterwards."""

    summary: str = Field(description="Short, specific one-line title")
    description: str = Field(description="2 to 4 sentences describing the problem")
    steps_to_reproduce: str = Field(description="Steps to reproduce, or 'Not provided'")
    expected: str = Field(description="Expected behaviour, or 'Not provided'")
    actual: str = Field(description="Actual behaviour, or 'Not provided'")
    environment: str = Field(description="Device, OS, browser or app version, or 'Not provided'")
    # Literal = Gemini may only answer one of these four words, so the value always matches Jira's priorities.
    # Literal[PRIORITIES] means the same as Literal["Highest", "High", "Medium", "Low"].
    priority: Literal[PRIORITIES] = Field(description="Priority from the rubric")
    priority_reason: str = Field(description="One sentence explaining the priority")


# --- The tools the agent may ask for (Phase 6). Both only search; code runs them (agent.py). ---
# The name, description and parameters are sent to Gemini, like the Field descriptions above.

SEARCH_TOOLS = [
    {
        "name": "search_similar_issues",
        "description": (
            "Search existing Jira issues by meaning (vector search), so different words for the same thing "
            "still match. Good for describing a symptom in your own words. Returns the closest issues."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "A short description of the problem, e.g. 'card declined at checkout'"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_jira_text",
        "description": (
            "Keyword search in Jira. Finds only issues that contain EVERY word of the query, so use 1 to 3 "
            "words, e.g. an exact error code like PAY-4002 or a feature name. Returns the newest matches."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "1 to 3 keywords, e.g. 'PAY-4002'"},
            },
            "required": ["query"],
        },
    },
]
SEARCH_TOOL_NAMES = [tool["name"] for tool in SEARCH_TOOLS]


# --- Helpers ---

def _clean(text):
    """Remove our tag names from untrusted text, so it can't close a tag early and add fake instructions."""
    return re.sub(r"</?(report|candidates|search_results)>", "", text, flags=re.IGNORECASE)


def _report_block(text):
    """Wrap untrusted Slack text in <report> tags."""
    return f"<report>\n{_clean(text)}\n</report>"


def _candidates_block(candidates):
    """Wrap the candidate Jira issues in <candidates> tags, one block of lines per issue."""
    lines = []
    for candidate in candidates:
        lines.append(f"Key: {candidate['key']}")
        lines.append(f"Summary: {candidate['summary']}")
        lines.append(f"Status: {candidate['status']}")
        lines.append(f"Description: {candidate['description']}")
        lines.append("")
    return "<candidates>\n" + _clean("\n".join(lines)) + "</candidates>"


def search_results_block(issues):
    """Format the issues one search found, for the agent: one "KEY | summary | status" line each, in tags."""
    # Jira text is untrusted too: issues the bot created contain text from Slack.
    if not issues:
        return "<search_results>\nNo issues found.\n</search_results>"
    lines = [f"{issue['key']} | {issue['summary']} | {issue['status']}" for issue in issues]
    return "<search_results>\n" + _clean("\n".join(lines)) + "\n</search_results>"


def _join_messages(messages):
    """Join the original report and the replies into one text, labelled in order."""
    parts = [f"Original report:\n{messages[0]}"]
    for number, reply in enumerate(messages[1:], start=1):
        parts.append(f"Reply {number}:\n{reply}")
    return "\n\n".join(parts)


def is_retryable(error):
    """Decide whether a failed Gemini call may be tried again: network trouble, rate limit or server error."""
    # A Gemini call only reads and answers, so repeating it is always safe (it just uses a bit more quota).
    # The Google library sends requests with httpx2 (a fork of httpx), so network errors are httpx2 errors.
    if isinstance(error, (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError)):
        return True  # network trouble, or no answer in time
    if isinstance(error, ModelRateLimitError):
        return True  # 429: too many requests (per minute, or the daily quota is used up)
    if isinstance(error, ModelAPIError):
        return True  # 5xx: a problem on Google's side
    return False  # 400, 401, 403, 404, an answer that doesn't fit the schema, a bug in our code, ...


# One retry rule for every Gemini call. Put @_retry_temporary_errors above a function to use it;
# each decorated function gets its own counter of tries.
_retry_temporary_errors = retry(
    retry=retry_if_exception(is_retryable),
    stop=stop_after_attempt(config.RETRY_ATTEMPTS) | stop_before_delay(config.RETRY_MAX_TOTAL_SECONDS),
    wait=wait_exponential_jitter(initial=config.RETRY_INITIAL_WAIT_SECONDS, max=config.RETRY_MAX_WAIT_SECONDS),
    before_sleep=before_sleep_log(logger, logging.WARNING),  # one log line before each retry
    reraise=True,  # after the last try, raise the real error (not a tenacity wrapper)
)


def is_rate_limited(error):
    """Return True if the error is Gemini's rate limit (429), e.g. so the user can be told exactly that."""
    return isinstance(error, ModelRateLimitError)


def _model(api_key):
    """Create the Gemini chat model for one API key, with our timeout and the library's own retries turned off."""
    # No temperature is set on purpose: this model uses fixed sampling settings and ignores them.
    return ChatGoogleGenerativeAI(
        model=config.LLM_MODEL,
        api_key=api_key,
        timeout=config.LLM_TIMEOUT_SECONDS,  # give up on a call that hangs; _retry_temporary_errors may retry it
        max_retries=0,  # one retry layer only: _retry_temporary_errors does the retrying
    )


# Which API key to use next: a position in config.GOOGLE_API_KEYS. It stays on a key until that key is
# rate-limited ("sticky"). Slack runs handlers in parallel threads, so it is read and changed under a lock.
_current_key = 0
_key_lock = threading.Lock()


def _call_gemini(send):
    """Run send(model) with the current API key; on a rate limit (429), switch to the next key and try again."""
    # Every key comes from a different Google Cloud project with its own quota, so the next key can be
    # tried at once, without waiting. Other errors (network, 5xx, a bad key) are not about one key's
    # quota, so they go straight up to _retry_temporary_errors as before.
    global _current_key
    keys = config.GOOGLE_API_KEYS
    last_error = None
    for _ in range(len(keys)):  # try each key at most once per call
        with _key_lock:
            index = _current_key % len(keys)
        try:
            return send(_model(keys[index]))
        except ModelRateLimitError as error:
            last_error = error
            with _key_lock:
                if _current_key % len(keys) == index:  # another thread may have switched already
                    _current_key = (index + 1) % len(keys)
            # The key itself is never logged, only its position in the list.
            logger.warning("Gemini API key %s of %s is rate limited (429)", index + 1, len(keys))
    # Every key is rate-limited. Raise the real error: _retry_temporary_errors waits and tries another
    # round, and after the last round this exact error is shown to the user.
    raise last_error


@_retry_temporary_errors
def _ask(system_prompt, user_message, schema):
    """Send the system prompt plus one user message to Gemini and return its answer as a `schema` object."""
    messages = [("system", system_prompt), ("human", user_message)]
    # If Gemini's answer doesn't match the schema, this raises an error instead of returning bad data.
    return _call_gemini(lambda model: model.with_structured_output(schema).invoke(messages))


# --- One function per LLM task ---

def classify(text):
    """Ask Gemini whether a Slack message is a bug report."""
    return _ask(prompts.CLASSIFY_PROMPT, _report_block(text), Classification)


def judge_duplicate(report_text, candidates):
    """Ask Gemini whether the report is the same problem as one of the candidate Jira issues."""
    user_message = _report_block(report_text) + "\n\n" + _candidates_block(candidates)
    return _ask(prompts.DUPLICATE_JUDGE_PROMPT, user_message, DuplicateVerdict)


def extract_details(messages):
    """Ask Gemini to pull the bug details out of the report and all replies."""
    return _ask(prompts.EXTRACT_DETAILS_PROMPT, _report_block(_join_messages(messages)), BugDetails)


def write_draft(messages):
    """Ask Gemini to write a Jira ticket draft from the report and all replies."""
    return _ask(prompts.WRITE_DRAFT_PROMPT, _report_block(_join_messages(messages)), TicketDraft)


# --- The duplicate investigator (Phase 6): the conversation and the loop live in agent.py ---

def start_investigation(report_text):
    """Return the first two messages of a duplicate investigation: the instructions and the report."""
    return [SystemMessage(content=prompts.INVESTIGATE_PROMPT), HumanMessage(content=_report_block(report_text))]


@_retry_temporary_errors
def agent_step(messages):
    """Send the investigation so far to Gemini, with the search tools, and return its reply (an AIMessage)."""
    # The reply either asks for searches (reply.tool_calls) or asks for none, which means the agent is done.
    # Repeating this call is safe: Gemini only answers. Our code runs the searches, outside this function.
    return _call_gemini(lambda model: model.bind_tools(SEARCH_TOOLS).invoke(messages))
