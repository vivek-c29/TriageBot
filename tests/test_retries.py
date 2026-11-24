"""Phase 5 tests: which errors are retried, for Jira (reads vs writes) and for Gemini. Nothing really waits."""

from types import SimpleNamespace

import httpx
import httpx2
import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage
from langchain_google_genai.chat_models import GoogleAPIError, GoogleAuthenticationError, GoogleRateLimitError

from triagebot import config
from triagebot.services import jira_client
from triagebot.services import llm

ISSUE_JSON = {"key": "PROJ-1", "fields": {"summary": "Login fails", "description": None, "status": {"name": "To Do"}}}
JIRA_URL = "https://example.atlassian.net/rest/api/3/issue"


def fake_jira(monkeypatch, answers):
    """Replace Jira with a fake that gives `answers` in order; return the list of requests it received."""
    # Each answer is an httpx.Response, or an httpx error class to raise (like a real network problem).
    requests = []

    def handler(request):
        """The fake Jira: one prepared answer per request."""
        requests.append(request)
        answer = answers[len(requests) - 1]
        if isinstance(answer, httpx.Response):
            return answer
        raise answer("simulated network problem", request=request)

    client = httpx.Client(base_url=config.JIRA_BASE_URL, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(jira_client, "_http", client)
    return requests


def status_error(status, headers=None):
    """An error like the one raise_for_status() raises when Jira answers with this status."""
    request = httpx.Request("POST", JIRA_URL)
    response = httpx.Response(status, headers=headers, request=request)
    return httpx.HTTPStatusError(f"Jira answered {status}", request=request, response=response)


def network_error(error_class):
    """A network error like httpx raises, e.g. httpx.ReadTimeout."""
    return error_class("simulated network problem", request=httpx.Request("POST", JIRA_URL))


def test_retry_transient(monkeypatch):
    """Jira answers 503, 503, then 200: the read succeeds on the third try."""
    requests = fake_jira(
        monkeypatch, [httpx.Response(503), httpx.Response(503), httpx.Response(200, json=ISSUE_JSON)]
    )

    issue = jira_client.get_issue("PROJ-1")

    assert issue == {"key": "PROJ-1", "summary": "Login fails", "description": "", "status": "To Do"}
    assert len(requests) == 3
    assert requests[0].url.path == "/rest/api/3/issue/PROJ-1"
    assert requests[0].url.params["fields"] == "summary,description,status"


def test_no_retry_on_400(monkeypatch):
    """A 400 (bad request) would fail the same way again, so it fails at once."""
    requests = fake_jira(
        monkeypatch,
        [httpx.Response(400, json={"errorMessages": ["bad request"]}), httpx.Response(200, json=ISSUE_JSON)],
    )

    with pytest.raises(httpx.HTTPStatusError):
        jira_client.get_issue("PROJ-1")
    assert len(requests) == 1


def test_jira_retry_rules():
    """Reads retry any temporary error; writes only when Jira surely didn't process the request."""
    table = [
        # (error, retry a read?, retry a write?)
        (network_error(httpx.ConnectError), True, True),  # never reached Jira
        (network_error(httpx.ConnectTimeout), True, True),
        (network_error(httpx.PoolTimeout), True, True),
        (network_error(httpx.ReadTimeout), True, False),  # may have reached Jira
        (network_error(httpx.RemoteProtocolError), True, False),
        (status_error(429), True, True),  # Jira did not process it
        (status_error(503), True, True),
        (status_error(502), True, False),  # a gateway problem: maybe processed
        (status_error(504), True, False),
        (status_error(500), False, False),  # trying again won't help
        (status_error(400), False, False),
        (status_error(401), False, False),
        (status_error(403), False, False),
        (status_error(404), False, False),
        (ValueError("a bug in our code"), False, False),
    ]
    for error, retry_read, retry_write in table:
        assert jira_client.is_retryable(error, is_write=False) is retry_read, repr(error)
        assert jira_client.is_retryable(error, is_write=True) is retry_write, repr(error)


def test_write_not_retried_on_read_timeout(monkeypatch):
    """A create that timed out may already exist in Jira, so it is not repeated; a create that got a 503 is."""
    requests = fake_jira(monkeypatch, [httpx.ReadTimeout, httpx.Response(201, json={"key": "PROJ-99"})])
    with pytest.raises(httpx.ReadTimeout):
        jira_client.create_issue("Login fails", "Description", "High", ["triagebot"])
    assert len(requests) == 1

    requests = fake_jira(monkeypatch, [httpx.Response(503), httpx.Response(201, json={"key": "PROJ-99"})])
    assert jira_client.create_issue("Login fails", "Description", "High", ["triagebot"]) == "PROJ-99"
    assert len(requests) == 2

    # Jira's search is a POST too, but it only reads, so the same timeout IS retried there.
    requests = fake_jira(monkeypatch, [httpx.ReadTimeout, httpx.Response(200, json={"issues": []})])
    assert jira_client.search_text("401") == []
    assert len(requests) == 2


def test_retry_after_respected(monkeypatch):
    """On a 429, Jira's Retry-After decides the wait, capped at RETRY_MAX_WAIT_SECONDS."""
    monkeypatch.setattr(config, "RETRY_MAX_WAIT_SECONDS", 10)

    def wait_after(error):
        """How long the Jira client would wait after this error (with a minimal fake tenacity retry_state)."""
        retry_state = SimpleNamespace(outcome=SimpleNamespace(exception=lambda: error), attempt_number=1)
        return jira_client._wait_before_retry(retry_state)

    assert wait_after(status_error(429, headers={"Retry-After": "2"})) == 2
    assert wait_after(status_error(429, headers={"Retry-After": "120"})) == 10  # capped
    # No usable Retry-After: the normal exponential backoff, which conftest.py sets to 0 seconds in tests.
    assert wait_after(status_error(429)) == 0
    assert wait_after(status_error(503)) == 0


def fake_gemini(monkeypatch, answers):
    """Replace the Gemini model class with a fake whose calls give `answers` in order; return what it recorded."""
    record = {"calls": 0, "settings": [], "tools": []}

    def invoke(messages):
        """The fake model call: raise the next prepared error, or return the next answer."""
        record["calls"] += 1
        answer = answers[record["calls"] - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def bind_tools(tools):
        """Fake bind_tools (used by agent_step): remembers the tools the model was given."""
        record["tools"].append(tools)
        return SimpleNamespace(invoke=invoke)

    def fake_model_class(**settings):
        """Stands in for ChatGoogleGenerativeAI(...) and remembers the settings it was created with."""
        record["settings"].append(settings)
        return SimpleNamespace(
            with_structured_output=lambda schema: SimpleNamespace(invoke=invoke),
            bind_tools=bind_tools,
        )

    monkeypatch.setattr(llm, "ChatGoogleGenerativeAI", fake_model_class)
    return record


def test_llm_retry_rules(monkeypatch):
    """Gemini calls retry network trouble, 429 and 5xx, but not e.g. a bad API key; the library's own retries are off."""
    answer = llm.Classification(is_bug=True, reason="login is broken")
    rate_limited = GoogleRateLimitError("Error calling model (RESOURCE_EXHAUSTED): 429")
    offline = httpx2.ConnectError("simulated network problem")  # the Google library uses httpx2

    record = fake_gemini(monkeypatch, [rate_limited, offline, answer])
    assert llm.classify("login is broken") == answer
    assert record["calls"] == 3
    assert record["settings"][0]["max_retries"] == 0  # one retry layer only
    assert record["settings"][0]["timeout"] == config.LLM_TIMEOUT_SECONDS

    # E.g. the daily quota is used up: give up after RETRY_ATTEMPTS tries instead of hanging.
    record = fake_gemini(monkeypatch, [rate_limited, rate_limited, rate_limited, answer])
    with pytest.raises(GoogleRateLimitError):
        llm.classify("login is broken")
    assert record["calls"] == config.RETRY_ATTEMPTS

    bad_key = GoogleAuthenticationError("Error calling model (UNAUTHENTICATED): 401")
    record = fake_gemini(monkeypatch, [bad_key, answer])
    with pytest.raises(GoogleAuthenticationError):
        llm.classify("login is broken")
    assert record["calls"] == 1

    server_error = GoogleAPIError(
        code=503, response_json={"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}}
    )
    assert llm.is_retryable(server_error) is True
    assert llm.is_retryable(httpx2.ReadTimeout("no answer in time")) is True
    assert llm.is_retryable(OutputParserException("not valid JSON")) is False  # a bad answer is not retried
    assert llm.is_retryable(ValueError("a bug in our code")) is False


def test_agent_step_retry(monkeypatch):
    """The agent's tool-calling step has the same retry rule, timeout and single retry layer as other Gemini calls."""
    reply = AIMessage(content="", tool_calls=[{"name": "search_jira_text", "args": {"query": "PAY-4002"}, "id": "c1"}])
    rate_limited = GoogleRateLimitError("Error calling model (RESOURCE_EXHAUSTED): 429")

    record = fake_gemini(monkeypatch, [rate_limited, reply])
    assert llm.agent_step(llm.start_investigation("Paying fails with PAY-4002")) == reply
    assert record["calls"] == 2
    assert record["settings"][0]["max_retries"] == 0
    assert record["settings"][0]["timeout"] == config.LLM_TIMEOUT_SECONDS
    assert record["tools"][0] == llm.SEARCH_TOOLS
