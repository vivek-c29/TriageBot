"""Small Jira Cloud client: search issues, read one issue, create issues, add comments, and ADF helpers.

Safety: on purpose there are NO delete, close, transition or edit functions here.
Robustness: temporary errors are retried (see is_retryable), but a write is repeated only when
Jira surely did not process it, so a retry can never create a second ticket.
"""

import logging

import httpx
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    stop_before_delay,
    wait_exponential_jitter,
)

from triagebot import config

logger = logging.getLogger(__name__)

# Characters with a special meaning in Jira's text search, e.g. "-" means NOT and "*" is a wildcard.
# search_text() escapes them so Jira treats them as normal characters, like the "-" in "PAY-4002".
SPECIAL_SEARCH_CHARACTERS = "+-&|!(){}[]^~*?:/"

# One HTTP client for every Jira call. It keeps connections open between calls,
# and tests replace it with a fake Jira (httpx.MockTransport).
_http = httpx.Client(
    base_url=config.JIRA_BASE_URL,
    auth=(config.JIRA_EMAIL, config.JIRA_API_TOKEN),
    headers={"Accept": "application/json"},
    timeout=config.JIRA_TIMEOUT_SECONDS,
)


# --- Sending requests, with retries ---

def _request(method, path, body=None):
    """Send ONE HTTP request to Jira and return the JSON reply; raise an error on a failed status."""
    response = _http.request(method, path, json=body)
    if response.is_error:
        # Jira's reply explains what went wrong, e.g. which field it rejected.
        logger.error("Jira %s %s failed with %s: %s", method, path, response.status_code, response.text)
    response.raise_for_status()
    return response.json()


def is_retryable(error, is_write):
    """Decide whether a failed Jira call may be tried again; a write only if Jira surely didn't process it."""
    # 1. The request never reached Jira (no connection was made): trying again is always safe.
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return True
    # 2. Other network trouble, e.g. no answer in time: the request may have reached Jira.
    #    Repeating a read is harmless, but a write may already have happened (a second ticket!).
    if isinstance(error, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return not is_write
    # 3. Jira answered with an error status.
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in (429, 503):
            return True  # "slow down" / "unavailable right now": Jira did not process the request
        if status in (502, 504):
            return not is_write  # a gateway problem: Jira may or may not have processed it
        return False  # 400, 401, 403, 404, 500, ...: the same request would fail again
    return False  # anything else is a bug in our code, not a temporary problem


# Exponential backoff with a little randomness: about 1 s, then about 2 s, ..., at most RETRY_MAX_WAIT_SECONDS.
_exponential_backoff = wait_exponential_jitter(
    initial=config.RETRY_INITIAL_WAIT_SECONDS, max=config.RETRY_MAX_WAIT_SECONDS
)


def _wait_before_retry(retry_state):
    """How long to wait before the next try: Jira's Retry-After on a 429, otherwise exponential backoff."""
    error = retry_state.outcome.exception()
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429:
        retry_after = error.response.headers.get("Retry-After", "")
        if retry_after.isdigit():  # a number of seconds, Jira's usual format
            return min(float(retry_after), config.RETRY_MAX_WAIT_SECONDS)
    return _exponential_backoff(retry_state)


# Shared by reads and writes: stop after RETRY_ATTEMPTS tries, and never start a new try once
# RETRY_MAX_TOTAL_SECONDS would be passed, so a long outage can't make the bot hang.
_STOP = stop_after_attempt(config.RETRY_ATTEMPTS) | stop_before_delay(config.RETRY_MAX_TOTAL_SECONDS)


@retry(
    retry=retry_if_exception(lambda error: is_retryable(error, is_write=False)),
    stop=_STOP,
    wait=_wait_before_retry,
    before_sleep=before_sleep_log(logger, logging.WARNING),  # one log line before each retry
    reraise=True,  # after the last try, raise the real error (not a tenacity wrapper)
)
def _read(method, path, body=None):
    """A Jira call that only reads (search, get an issue), so it is safe to repeat."""
    return _request(method, path, body)


@retry(
    retry=retry_if_exception(lambda error: is_retryable(error, is_write=True)),
    stop=_STOP,
    wait=_wait_before_retry,
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def _write(method, path, body=None):
    """A Jira call that changes something (create, comment): repeated only if Jira surely didn't process it."""
    return _request(method, path, body)


# --- Reading issues ---

def _to_issue(raw_issue):
    """Turn one issue from Jira's JSON into a simple dict: key, summary, description, status."""
    fields = raw_issue["fields"]
    return {
        "key": raw_issue["key"],
        "summary": fields["summary"],
        "description": adf_to_text(fields.get("description")),
        "status": fields["status"]["name"],
    }


def _search(jql, max_results=None):
    """Run a JQL search and return simple issue dicts: from every page, or only the first max_results issues."""
    issues = []
    body = {"jql": jql, "fields": ["summary", "description", "status"]}
    if max_results is not None:
        body["maxResults"] = max_results  # Jira puts at most this many issues on one page
    while True:
        # Jira's search is a POST, but it only reads, so it may be retried like any read.
        data = _read("POST", "/rest/api/3/search/jql", body)
        for raw_issue in data.get("issues", []):
            issues.append(_to_issue(raw_issue))
        # Jira sends a nextPageToken while more pages exist; on the last page it is missing.
        next_page_token = data.get("nextPageToken")
        if not next_page_token or max_results is not None:
            break  # the last page, or the caller wanted only the first page of max_results issues
        body["nextPageToken"] = next_page_token
    return issues


def get_all_issues():
    """Return every issue in the Jira project, oldest first."""
    return _search(f'project = "{config.JIRA_PROJECT_KEY}" ORDER BY created ASC')


def get_issue(key):
    """Return one issue as a simple dict: key, summary, description, status (read-only)."""
    return _to_issue(_read("GET", f"/rest/api/3/issue/{key}?fields=summary,description,status"))


def search_text(text, max_results=None):
    """Return project issues containing all the given words (keyword search, good for error codes), newest first."""
    # A " or \ could end or break the JQL string itself, so remove those two completely.
    # (This happens first, so the backslashes added below are not removed again.)
    text = text.replace("\\", " ").replace('"', " ")
    # Escape every other special character by putting \\ in front of it. The JQL string turns \\
    # into a single \, and Jira's search engine then reads e.g. \- as a plain hyphen.
    for character in SPECIAL_SEARCH_CHARACTERS:
        text = text.replace(character, "\\\\" + character)
    words = " ".join(text.split())
    if not words:
        return []  # nothing left to search for, e.g. the text was only punctuation
    jql = f'project = "{config.JIRA_PROJECT_KEY}" AND text ~ "{words}" ORDER BY created DESC'
    return _search(jql, max_results)


# --- Writing (only ever called after a human's click) ---

def create_issue(summary, description, priority, labels):
    """Create a Bug in the project and return its key, e.g. "PROJ-23"."""
    body = {
        "fields": {
            "project": {"key": config.JIRA_PROJECT_KEY},
            "issuetype": {"name": "Bug"},
            "summary": summary,
            "description": adf(description),
            "priority": {"name": priority},
            "labels": labels,
        }
    }
    data = _write("POST", "/rest/api/3/issue", body)
    logger.info("Created Jira issue %s", data["key"])
    return data["key"]


def add_comment(key, text):
    """Add a plain-text comment to an existing issue."""
    _write("POST", f"/rest/api/3/issue/{key}/comment", {"body": adf(text)})
    logger.info("Added a comment to Jira issue %s", key)


# --- Links and Atlassian Document Format (ADF) ---

def issue_url(key):
    """Return the browser link for an issue, e.g. https://<site>.atlassian.net/browse/PROJ-23."""
    return f"{config.JIRA_BASE_URL}/browse/{key}"


def adf(text):
    """Turn plain text into an Atlassian Document Format (ADF) document, one paragraph per line."""
    paragraphs = []
    for line in text.splitlines():
        if line.strip():  # skip blank lines: ADF does not allow empty text pieces
            paragraphs.append({"type": "paragraph", "content": [{"type": "text", "text": line}]})
    return {"type": "doc", "version": 1, "content": paragraphs}


def adf_to_text(node):
    """Turn an ADF document (or one part of it) back into plain text; None becomes ""."""
    if not node:
        return ""  # issues without a description have None here
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "hardBreak":
        return "\n"
    # Every other node holds child nodes in "content": convert those first (this is recursion).
    children = [adf_to_text(child) for child in node.get("content", [])]
    if node.get("type") in ("paragraph", "heading", "codeBlock"):
        # The children are pieces of one block of text (e.g. plain + bold), so glue them together.
        return "".join(children)
    # Other nodes (the doc itself, lists, tables...) hold blocks, so put each block on its own line.
    return "\n".join(child for child in children if child)
