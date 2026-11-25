"""Loads settings from .env and exposes them as plain variables."""

import os

from dotenv import load_dotenv

# Copy the keys from .env into the environment (os.environ).
# LangSmith reads its LANGSMITH_* keys from there by itself, so this file doesn't list them.
load_dotenv()


def _required(name):
    """Return the value of a required .env key, or stop with an error naming the missing key."""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required setting {name} in .env (see .env.example)")
    return value


# --- Secrets and IDs (required) ---

SLACK_BOT_TOKEN = _required("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = _required("SLACK_APP_TOKEN")
BUGS_CHANNEL_ID = _required("BUGS_CHANNEL_ID")
APPROVAL_CHANNEL_ID = _required("APPROVAL_CHANNEL_ID")

# "U111,U222" in .env becomes ["U111", "U222"] here.
APPROVER_USER_IDS = [
    user_id.strip() for user_id in _required("APPROVER_USER_IDS").split(",") if user_id.strip()
]

# Remove a trailing "/" so we can safely write JIRA_BASE_URL + "/rest/...".
JIRA_BASE_URL = _required("JIRA_BASE_URL").rstrip("/")
JIRA_EMAIL = _required("JIRA_EMAIL")
JIRA_API_TOKEN = _required("JIRA_API_TOKEN")
JIRA_PROJECT_KEY = _required("JIRA_PROJECT_KEY")

def _gemini_api_keys():
    """Return the Gemini API keys as a list: GOOGLE_API_KEYS ("key1,key2"), or else the single GOOGLE_API_KEY."""
    # Each key should come from a different Google Cloud project: rate limits are per project, and
    # llm.py switches to the next key when one is rate-limited. The order is the order they are tried in.
    text = os.getenv("GOOGLE_API_KEYS", "").strip() or _required("GOOGLE_API_KEY")
    keys = [key.strip() for key in text.split(",") if key.strip()]
    if not keys:
        raise RuntimeError("GOOGLE_API_KEYS in .env has no keys in it (see .env.example)")
    return keys


GOOGLE_API_KEYS = _gemini_api_keys()
LLM_MODEL = _required("LLM_MODEL")


# --- Tunable settings (optional, with defaults) ---

DB_PATH = os.getenv("DB_PATH", "data/triage.db")
CHROMA_PATH = os.getenv("CHROMA_PATH", "data/chroma")
DUPLICATE_DISTANCE_CUTOFF = float(os.getenv("DUPLICATE_DISTANCE_CUTOFF", "0.6"))
DUPLICATE_CANDIDATES = int(os.getenv("DUPLICATE_CANDIDATES", "5"))  # how many similar issues to fetch
MAX_QUESTION_ROUNDS = int(os.getenv("MAX_QUESTION_ROUNDS", "2"))
SUMMARY_MAX_CHARS = int(os.getenv("SUMMARY_MAX_CHARS", "80"))
EDIT_FIELD_MAX_CHARS = int(os.getenv("EDIT_FIELD_MAX_CHARS", "2000"))  # longest text an approver may type into a field of the Edit form (v1.1)
MAX_TOOL_CALLS = int(os.getenv("MAX_TOOL_CALLS", "3"))  # the agent's search budget per report (Phase 6)

# How find_duplicate gathers candidates: "simple" = one vector search (Phase 3), "agent" = the LLM's own searches (Phase 6).
DEDUPE_MODE = os.getenv("DEDUPE_MODE", "simple").strip().lower()
if DEDUPE_MODE not in ("simple", "agent"):
    # Stop at once: a typo like "agnet" would otherwise silently run the simple version.
    raise RuntimeError(f"DEDUPE_MODE must be 'simple' or 'agent', not {DEDUPE_MODE!r} (see .env.example)")

# Timeouts and retries for Jira and Gemini (temporary errors only: see is_retryable in jira_client.py and llm.py).
JIRA_TIMEOUT_SECONDS = float(os.getenv("JIRA_TIMEOUT_SECONDS", "10"))
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "30"))
RETRY_ATTEMPTS = int(os.getenv("RETRY_ATTEMPTS", "3"))  # tries in total, including the first one
RETRY_INITIAL_WAIT_SECONDS = float(os.getenv("RETRY_INITIAL_WAIT_SECONDS", "1"))
RETRY_MAX_WAIT_SECONDS = float(os.getenv("RETRY_MAX_WAIT_SECONDS", "8"))  # longest single wait; also caps Retry-After
RETRY_MAX_TOTAL_SECONDS = float(os.getenv("RETRY_MAX_TOTAL_SECONDS", "30"))  # no new try starts after this
