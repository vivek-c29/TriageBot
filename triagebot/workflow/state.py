"""The state LangGraph keeps for one bug report (one Slack thread). See docs/PLAN.md section 5."""

from typing import TypedDict


class TriageState(TypedDict):
    """Everything the bot remembers about one report. LangGraph saves it after every node."""

    channel: str                 # Slack channel ID of #bugs
    thread_ts: str               # ts of the original message: the ID of the whole conversation
    reporter_id: str             # Slack user ID of the person who reported the bug
    messages: list[str]          # the original report, then each reply, in order
    is_bug: bool                 # result of classify
    classify_reason: str         # one sentence explaining why (useful in logs)
    duplicate: dict | None       # {key, summary, status, url} of a likely duplicate
    duplicate_answer: str | None # the reporter's answer to "is it the same problem?": "same" | "different" | None
    details: dict                # {platform, error_message, steps, expected, actual}; None = unknown
    missing: list[str]           # e.g. ["platform"]; decided by code, not by the LLM
    questions_asked: int         # how many rounds of questions so far
    draft: dict                  # the ticket draft: TicketDraft fields plus "labels"
    waiting_for: str | None      # "reporter_reply" | "duplicate_answer" | "approval" | None
    approval_msg_ts: str | None  # ts of the approval card, to edit it later
    decision: dict | None        # the approver's click: {"decision": "approve" | "reject" | "edit", "by": "U123", ...}
    edited_by: str | None        # the last approver who changed the draft with the Edit button (v1.1)
    jira_key: str | None         # e.g. "PROJ-23" once created; guards against creating twice
    outcome: str | None          # "not_bug" | "duplicate" | "created" | "rejected"
