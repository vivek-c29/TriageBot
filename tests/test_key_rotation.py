"""Tests for Gemini API key rotation: switch keys on a rate limit, and show the real error when all are limited."""

import logging
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langchain_google_genai.chat_models import GoogleAPIError, GoogleAuthenticationError, GoogleRateLimitError

import app
from triagebot import config
from triagebot.services import llm
from triagebot.services import slack_ui
from triagebot.workflow import graph

ANSWER = llm.Classification(is_bug=True, reason="login is broken")
THREAD_TS = "1700000000.000007"


def rate_limited():
    """A fresh 429 error, like the one Gemini gives when a project's quota is used up."""
    return GoogleRateLimitError("Error calling model (RESOURCE_EXHAUSTED): 429 quota exceeded")


@pytest.fixture(autouse=True)
def two_keys(monkeypatch):
    """Every test here starts with two keys, on the first one."""
    monkeypatch.setattr(config, "GOOGLE_API_KEYS", ["key-A", "key-B"])
    monkeypatch.setattr(llm, "_current_key", 0)


def fake_gemini_per_key(monkeypatch, answers):
    """A fake Gemini whose answers depend on the API key; returns the list of keys, one per call."""
    # answers = {"key-A": [error or answer, ...], "key-B": [...]}: each call takes the next one for its key.
    used_keys = []

    def fake_model_class(**settings):
        """Stands in for ChatGoogleGenerativeAI(...) created with one API key."""
        key = settings["api_key"]

        def invoke(messages):
            """The fake call: remember the key, then raise or return this key's next prepared answer."""
            used_keys.append(key)
            answer = answers[key].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        runnable = SimpleNamespace(invoke=invoke)
        return SimpleNamespace(with_structured_output=lambda schema: runnable, bind_tools=lambda tools: runnable)

    monkeypatch.setattr(llm, "ChatGoogleGenerativeAI", fake_model_class)
    return used_keys


def test_switches_key_on_rate_limit(monkeypatch):
    """Key A is rate-limited, so the same call is tried at once with key B, and later calls stay on B."""
    used_keys = fake_gemini_per_key(monkeypatch, {"key-A": [rate_limited()], "key-B": [ANSWER, ANSWER]})

    assert llm.classify("login is broken") == ANSWER
    assert used_keys == ["key-A", "key-B"]

    assert llm.classify("login is broken") == ANSWER
    assert used_keys == ["key-A", "key-B", "key-B"]  # "sticky": no need to hit key A again


def test_all_keys_rate_limited_raises_real_error(monkeypatch, caplog):
    """If every key is rate-limited in every round, the real 429 error is raised; keys never appear in logs."""
    attempts = config.RETRY_ATTEMPTS
    used_keys = fake_gemini_per_key(
        monkeypatch, {"key-A": [rate_limited()] * attempts, "key-B": [rate_limited()] * attempts}
    )

    with caplog.at_level(logging.WARNING):
        with pytest.raises(GoogleRateLimitError, match="RESOURCE_EXHAUSTED"):
            llm.classify("login is broken")

    assert used_keys == ["key-A", "key-B"] * attempts  # each round tries both keys, then tenacity retries
    assert "Gemini API key 1 of 2 is rate limited" in caplog.text
    assert "key-A" not in caplog.text and "key-B" not in caplog.text


def test_other_errors_do_not_switch_keys(monkeypatch):
    """A server error or a bad key is not about one key's quota, so the key stays the same."""
    server_error = GoogleAPIError(code=503, response_json={"error": {"code": 503, "message": "overloaded"}})
    used_keys = fake_gemini_per_key(monkeypatch, {"key-A": [server_error, ANSWER], "key-B": []})
    assert llm.classify("login is broken") == ANSWER
    assert used_keys == ["key-A", "key-A"]  # retried by tenacity on the same key

    bad_key = GoogleAuthenticationError("Error calling model (UNAUTHENTICATED): 401")
    used_keys = fake_gemini_per_key(monkeypatch, {"key-A": [bad_key], "key-B": [ANSWER]})
    with pytest.raises(GoogleAuthenticationError):  # fails loudly, so the key in .env gets fixed
        llm.classify("login is broken")
    assert used_keys == ["key-A"]


def test_agent_step_switches_key(monkeypatch):
    """The agent's tool-calling step uses the same key switching."""
    reply = AIMessage(content="", tool_calls=[{"name": "search_jira_text", "args": {"query": "PAY-4002"}, "id": "c1"}])
    used_keys = fake_gemini_per_key(monkeypatch, {"key-A": [rate_limited()], "key-B": [reply]})

    assert llm.agent_step(llm.start_investigation("Paying fails with PAY-4002")) == reply
    assert used_keys == ["key-A", "key-B"]


def test_gemini_api_keys_setting(monkeypatch):
    """GOOGLE_API_KEYS "a, b,," becomes ["a", "b"]; without it, the single GOOGLE_API_KEY is used."""
    monkeypatch.setenv("GOOGLE_API_KEYS", " key-1, key-2,, ")
    assert config._gemini_api_keys() == ["key-1", "key-2"]

    monkeypatch.delenv("GOOGLE_API_KEYS")
    monkeypatch.setenv("GOOGLE_API_KEY", "only-key")
    assert config._gemini_api_keys() == ["only-key"]


def test_rate_limit_message_shown_to_user(fake, posts, triage, monkeypatch):
    """When every key is rate-limited, the user sees the real rate-limit error (never a key), not the general text."""
    monkeypatch.setattr(app, "triage", triage)
    error = GoogleRateLimitError("Error calling model (RESOURCE_EXHAUSTED): 429 quota exceeded for key-A")

    def rate_limited_classify(text):
        """Fake classify that fails like Gemini after every key was rate-limited."""
        raise error

    monkeypatch.setattr(llm, "classify", rate_limited_classify)
    state = graph.new_state(config.BUGS_CHANNEL_ID, THREAD_TS, "U_REPORTER", "login broken")
    assert app.run_graph(THREAD_TS, state, expected_waiting_for=None) is True  # no crash

    assert [post["text"] for post in posts] == [slack_ui.rate_limited_text(error)]
    assert "RESOURCE_EXHAUSTED" in posts[0]["text"]
    assert "rate-limited on every API key" in posts[0]["text"]
    assert "key-A" not in posts[0]["text"]  # replaced by "[key hidden]"
