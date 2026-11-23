"""Run the triage flow in the terminal, without Slack. You play the reporter and the approver.

New report:            python cli.py
Continue a saved run:  python cli.py --resume <thread_ts>
"""

import argparse
import logging
import sys
import time

from langgraph.types import Command

from triagebot import config
from triagebot.services import jira_client
from triagebot.services import llm
from triagebot.services import slack_ui
from triagebot.workflow import graph

CLI_REPORTER_ID = "U_CLI"  # stand-in Slack user ID for the person typing the bug report


def ask_text(prompt):
    """Read a non-empty line from the terminal; empty input is asked again (saves an LLM call)."""
    text = ""
    while not text:
        text = input(prompt).strip()
    return text


def ask_choice(prompt, choices):
    """Read one of the allowed words from the terminal, asking again until the answer is valid."""
    answer = ""
    while answer not in choices:
        answer = input(prompt).strip().lower()
    return answer


def answer_for(values):
    """Ask in the terminal for whatever the paused graph is waiting for, and return the resume value."""
    waiting_for = values["waiting_for"]
    if waiting_for == "reporter_reply":
        return ask_text("\nYour reply: ")
    if waiting_for == "duplicate_answer":
        if ask_choice("\nIs it the same bug? (yes/no): ", ["yes", "no"]) == "yes":
            return "same"
        return "different"
    if waiting_for == "approval":
        # In the terminal you are the approver: use the first approver ID from .env.
        if ask_choice("\nApprover: create the ticket or reject it? (create/reject): ", ["create", "reject"]) == "create":
            return {"decision": "approve", "by": config.APPROVER_USER_IDS[0]}
        return {"decision": "reject", "by": config.APPROVER_USER_IDS[0]}
    raise ValueError(f"Unknown waiting_for: {waiting_for!r}")


def pending_prompt(values):
    """Rebuild the message a paused run is waiting on (shown again by --resume)."""
    waiting_for = values["waiting_for"]
    if waiting_for == "reporter_reply":
        return slack_ui.questions_text(values["missing"])
    if waiting_for == "duplicate_answer":
        return slack_ui.duplicate_question_text(values["duplicate"])
    if waiting_for == "approval":
        return slack_ui.approval_card_text(values)
    raise ValueError(f"Unknown waiting_for: {waiting_for!r}")


def run_until_done(triage, run_config, graph_input):
    """Run the graph; each time it pauses, ask in the terminal and resume, until it ends."""
    triage.invoke(graph_input, run_config)
    values = triage.get_state(run_config).values
    while values["waiting_for"] is not None:
        triage.invoke(Command(resume=answer_for(values)), run_config)
        values = triage.get_state(run_config).values
    return values


def show_result(values):
    """Print how the run ended."""
    outcome = values["outcome"]
    if outcome == "not_bug":
        print(f"\nDone: not a bug, so the bot stayed silent. Reason: {values['classify_reason']}")
    elif outcome == "duplicate":
        print(f"\nDone: linked to {values['duplicate']['key']}: {values['duplicate']['url']}")
    elif outcome == "created":
        print(f"\nDone: created {values['jira_key']}: {jira_client.issue_url(values['jira_key'])}")
    elif outcome == "rejected":
        print("\nDone: rejected, nothing was created in Jira.")


def start(triage, thread_ts, run_config):
    """Ask for a new bug report in the terminal and run it until it ends."""
    text = ask_text("Bug report: ")
    print(f"(thread_ts = {thread_ts}. If you stop, continue with: python cli.py --resume {thread_ts})")
    state = graph.new_state(config.BUGS_CHANNEL_ID, thread_ts, CLI_REPORTER_ID, text)
    show_result(run_until_done(triage, run_config, state))


def resume(triage, run_config):
    """Continue a saved run: answer what it is waiting on, or finish a step that was cut off."""
    snapshot = triage.get_state(run_config)  # loaded from SQLite
    if not snapshot.values:
        print("No saved run with that thread_ts.")
    elif not snapshot.next:
        print("This run has already finished.")
        show_result(snapshot.values)
    elif snapshot.values["waiting_for"] is not None:
        print("\nThe bot is waiting for an answer to:\n" + pending_prompt(snapshot.values))
        show_result(run_until_done(triage, run_config, Command(resume=answer_for(snapshot.values))))
    else:
        # The run stopped in the middle of a step (e.g. Ctrl+C or an error during an LLM call).
        # Input None tells LangGraph: continue from the last saved step.
        show_result(run_until_done(triage, run_config, None))


def print_resume_hint(triage, run_config, thread_ts):
    """Tell the user how to continue, if this thread has a saved run."""
    if triage.get_state(run_config).values:
        print(f"Continue later with: python cli.py --resume {thread_ts}")


def main():
    """Start a new report, or continue a saved one with --resume <thread_ts>."""
    sys.stdout.reconfigure(encoding="utf-8")  # so emoji print even when output goes to a file
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs every request at INFO; too noisy

    parser = argparse.ArgumentParser(description="Run TriageBot in the terminal, without Slack.")
    parser.add_argument("--resume", metavar="THREAD_TS", help="continue a saved run")
    args = parser.parse_args()

    triage = graph.build_graph(graph.open_checkpointer())
    thread_ts = args.resume or f"{time.time():.6f}"  # looks like a Slack ts, e.g. 1732200000.123456
    run_config = {"configurable": {"thread_id": thread_ts}}  # thread_id = thread_ts (CLAUDE.md rule)
    try:
        if args.resume:
            resume(triage, run_config)
        else:
            start(triage, thread_ts, run_config)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
        print_resume_hint(triage, run_config, thread_ts)
    except Exception as error:
        if llm.is_rate_limited(error):
            # Every Gemini key is rate-limited: show the real error, with no long traceback.
            print("\n" + slack_ui.rate_limited_text(error))
            print_resume_hint(triage, run_config, thread_ts)
            return
        print("\nSomething went wrong (details below).")
        print_resume_hint(triage, run_config, thread_ts)
        raise


if __name__ == "__main__":
    main()
