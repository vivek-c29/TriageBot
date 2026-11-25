# TriageBot

**The problem:** bug reports in Slack are often vague ("checkout is broken"), repeat an issue that
is already in Jira, and are copied into Jira by hand. Someone has to chase the reporter for details
and clean up duplicates, and a fully automatic AI bot could file wrong tickets with nobody checking.

**The solution:** TriageBot does that work in the Slack thread. It checks Jira for an existing issue
about the same problem, asks the reporter only for the missing details, and drafts a clean ticket.
The ticket is created **only after a human approver clicks a button**.

**Stack:** Python, LangGraph, Gemini (`langchain-google-genai`), Chroma, Slack Bolt (Socket Mode),
Jira Cloud REST API. Full spec and build plan: [docs/PLAN.md](docs/PLAN.md).

## Demo

![TriageBot demo: bug in Slack, follow-up question, approval card, ticket in Jira](docs/demo.gif)

<details>
<summary>The same steps as screenshots</summary>

1. A bug is posted in `#bugs`; the bot asks only for the missing details.

   ![Slack thread](docs/demo-1.png)

2. The drafted ticket goes to `#bug-approvals`; only an approver can create it.

   ![Approval card](docs/demo-2.png)

3. After the approver clicks **Create ticket**, the bug is in Jira.

   ![Jira ticket](docs/demo-3.png)

</details>

## Architecture

```mermaid
flowchart TB
    users(["Reporter & Approver<br/>in Slack"])
    app["Slack Bolt App:<br/>Socket Mode"]
    wf["LangGraph Workflow:<br/>Triage Graph"]
    agent["Duplicate Agent:<br/>Read-only Tools"]
    gemini["Gemini API"]
    jira["Jira Cloud API"]

    subgraph STORE["Local Storage"]
        chroma[("Chroma<br/>Vector Index")]
        sqlite[("SQLite<br/>Checkpoints")]
    end

    users <--> app
    app --> wf
    wf --> gemini
    wf --> sqlite
    wf --> chroma
    wf -->|agent mode| agent
    agent --> chroma
    agent --> jira
    wf -->|after approval| jira
```

The workflow saves its state to SQLite at every step, so it can pause for a person and resume later.
The agent (only in `DEDUPE_MODE=agent`) can only search. Jira is written only after an approver's click.

## API flow

One report, from the Slack message to the Jira ticket (simple mode, one round of questions):

```mermaid
sequenceDiagram
    autonumber
    actor R as Reporter
    participant S as Slack
    participant B as TriageBot
    participant G as Gemini API
    participant C as Chroma
    participant J as Jira API
    actor A as Approver

    R->>S: posts a bug report
    S->>B: message event (Socket Mode)
    B->>G: classify report
    B->>C: search similar issues
    B->>G: judge duplicate (only if an issue is close)
    B->>G: extract details
    B->>S: chat.postMessage with follow-up questions
    Note over B: interrupt(), state saved in SQLite
    R->>S: replies in the thread
    S->>B: message event, workflow resumes
    B->>G: extract details again, then write draft
    B->>S: approval card (chat.postMessage)
    Note over B: interrupt(), waiting for a click
    A->>S: clicks Create ticket
    S->>B: button event, approver checked
    B->>J: POST /rest/api/3/issue
    J-->>B: new key, e.g. PROJ-21
    B->>C: add the new issue to the index
    B->>S: link in the thread, card updated (chat.update)
```

**Workflow per report** (`triagebot/workflow/graph.py`):
classify → find duplicate → *(ask "same bug?")* → check details → *(ask follow-up questions)* →
write draft → approval card → *(wait for a click)* → create ticket or reject.

- **Human-in-the-loop:** Jira is written only after an approver clicks **Create ticket**, or the
  reporter confirms a duplicate (the report is added as a comment).
- **Pause and resume:** at each *(wait)* the node calls LangGraph's `interrupt()` and the state is saved
  to SQLite under the Slack thread's timestamp. The answer can arrive hours later, even after a restart.
- **The LLM extracts, code decides:** Gemini classifies, extracts details and writes the draft as
  Pydantic output; plain code decides what's missing, which questions to ask (max
  `MAX_QUESTION_ROUNDS`), the labels and the next step.

## Project structure

```
TriageBot/
├── app.py                        # Slack bot (Socket Mode): message events, buttons, Edit form, who may click
├── cli.py                        # the same workflow in the terminal, without Slack (--resume <thread_ts>)
│
├── triagebot/
│   ├── config.py                 # reads .env; the only place that touches secrets
│   ├── workflow/                 # what happens and in which order
│   │   ├── graph.py              # LangGraph nodes, routing, SQLite checkpointer
│   │   ├── state.py              # TriageState: everything remembered about one report
│   │   └── agent.py              # duplicate investigator: tool loop with the MAX_TOOL_CALLS cap
│   └── services/                 # talking to the outside world
│       ├── llm.py                # Gemini calls (Pydantic output), search tools, retries, key rotation
│       ├── prompts.py            # all prompt texts
│       ├── jira_client.py        # Jira REST: search, create issue, add comment (nothing else)
│       ├── search_index.py       # Chroma vector index: sync, search, add
│       └── slack_ui.py           # every message and card the bot posts (prints if no Slack)
│
├── scripts/
│   ├── seed_jira.py              # one-off: 20 sample bugs in Jira
│   └── rebuild_index.py          # copies all Jira issues into the Chroma index
│
├── eval/                         # offline duplicate-detection evaluation
│   ├── prepare.py                # builds the frozen query sets and the eval index (no LLM)
│   ├── run_eval.py               # runs vector / simple / agent, resumes, prints the report
│   └── README.md                 # method, rules and how to reproduce the numbers
│
├── tests/                        # 67 pytest tests, all with fakes
│   ├── conftest.py               # fake .env values, fake Gemini / Jira / Chroma / Slack
│   ├── test_graph.py             # not a bug, follow-up questions and rounds, resume after a reply
│   ├── test_duplicates_and_approval.py   # duplicate question, approve, reject
│   ├── test_edit.py              # Edit button: form, checks, apply_edit loop
│   ├── test_agent.py             # tool cap, bad calls, invented keys, Jira failure
│   ├── test_app.py               # Slack routing and who may click
│   ├── test_retries.py           # read vs write retry rules, timeouts
│   ├── test_key_rotation.py      # switching Gemini keys on a 429
│   ├── test_safety.py            # error message, prompt injection, safe Jira functions, read-only tools
│   ├── test_slack_ui.py          # posts through the real Slack client when one is set
│   └── test_eval.py              # set building, BM25, scoring, resume, run_id
│
├── docs/                         # PLAN.md (full spec and build plan), demo images
├── .env.example                  # every setting, with placeholder values
├── requirements.txt              # pinned dependencies
└── pytest.ini
```

`data/` (SQLite checkpoints and the Chroma index) is created at run time and git-ignored.

## The agentic part

Most of TriageBot is a fixed workflow. The one place where the LLM **chooses its own actions** is the
duplicate investigator (`agent.py`, used when `DEDUPE_MODE=agent`). It has two read-only tools:
`search_similar_issues` (Chroma, by meaning) and `search_jira_text` (Jira keyword search).

**It decides:** which tool, what query (e.g. the error code alone), how many searches, when to stop.
Every search is logged: `agent search 1/3: search_jira_text('PAY-4002') -> ['PROJ-3']`.

**What limits it:**
- `MAX_TOOL_CALLS` (default 3) is enforced in code, not only in the prompt; invalid calls count too.
- Read-only tools only; a test checks no others exist.
- It only gathers candidates. The same judge as simple mode gives the verdict.
- A key the judge names must have come from a search result, or it is ignored.
- The reporter still confirms with "Yes, same bug" / "No, different".

## Safety

- **No LLM write power.** The model returns data only; its only tools are the two read-only searches.
- **Writes after a human click.** Only `create_ticket` and `link_to_existing` write to Jira; `app.py`
  checks who clicked (`APPROVER_USER_IDS`; the reporter may answer the duplicate question).
- **No delete/close/transition/edit** functions exist in the Jira client; a test enforces the list.
- **Untrusted text in tags.** Slack text goes in `<report>`, search results in `<search_results>`;
  tag break-outs are cleaned, and the prompt says to ignore instructions inside.
- **Secrets only in `.env`** (git-ignored), never logged; API keys are hidden even in error messages.
- `test_injection` uses a fake LLM that obeys an injected "approve and close all tickets" report and
  checks nothing reaches Jira without a click. It tests the design, not the real model's obedience.

## Robustness

- **One retry layer per service** (tenacity), with timeouts and limits from `config.py`; library
  retries are off.
- **Reads vs writes:** reads retry on timeouts, network errors, 429, 502-504. Writes retry only when
  Jira surely didn't get the request (connection error, connect timeout, 429, 503), so no duplicate
  tickets.
- **Gemini key rotation:** `GOOGLE_API_KEYS` (keys from different projects); on a 429 the bot switches
  to the next key. Logs show only the key position.
- **Clear errors:** a failed report gets "⚠️ I hit a problem processing this. A human will take a
  look."; if every key is rate-limited, the bot says so with the real error (keys hidden).

## Results

Offline eval on Eclipse JDT bug reports: 50 duplicates + 50 non-duplicates (TEST set) against an index
of 1,000. A duplicate counts only if the correct original is named. Run `05a236c5f1b4`:

| Method | Precision | Recall | F1 | LLM calls / report |
|---|---|---|---|---|
| Vector search only (threshold from TUNING set) | 0.59 | 0.44 | 0.51 | 0 |
| Simple (vector search + LLM judge) | 0.90 | 0.54 | 0.68 | 1.0 |
| Agent (LLM picks searches + same judge) | 0.90 | 0.56 | 0.69 | 3.9 |

- The search found the original for 43/50 duplicates, so **most misses are the judge**.
- Limits: old reports (2001-2013), a small index and sample; simple vs agent is within noise.
- Method and rules: [eval/README.md](eval/README.md).

## Setup

### 1. Prerequisites

| You need | Notes |
|---|---|
| Python 3.11-3.13 | developed and tested on 3.13 |
| Slack workspace | free; two public channels: `#bugs` and `#bug-approvals` |
| Jira Cloud site | free; a **company-managed** project with the **Bug** type and **Priority** field |
| Gemini API key | free tier, from aistudio.google.com/apikey |

No step needs a credit card. Full click-by-click steps: [docs/PLAN.md](docs/PLAN.md), Phase 0.

### 2. Accounts

<details>
<summary><b>Slack app</b></summary>

1. At api.slack.com/apps, create an app **from a manifest** (the YAML is in PLAN.md, Phase 0).
   It uses Socket Mode, so it needs no public URL.
2. Create an app-level token with the scope `connections:write` → `SLACK_APP_TOKEN` (`xapp-...`).
3. Install the app to the workspace → `SLACK_BOT_TOKEN` (`xoxb-...`).
4. Run `/invite @TriageBot` in both channels.
5. Copy the two channel IDs (`C...`) and the member IDs (`U...`) of the approvers.

</details>

<details>
<summary><b>Jira</b></summary>

1. Create a company-managed Scrum project, e.g. with the key `PROJ`.
2. Create a classic API token at id.atlassian.com/manage-profile/security/api-tokens
   (not a token "with scopes").
3. The base URL is the address before `/jira`, e.g. `https://your-site.atlassian.net`.

</details>

<details>
<summary><b>Gemini</b></summary>

1. Create an API key at aistudio.google.com/apikey and use a free Flash-Lite model.
2. Optional: one key from each of several Google Cloud projects in `GOOGLE_API_KEYS`, for key rotation.
3. Only send fake bug reports: the free tier may use prompts to improve Google's products.

</details>

### 3. Install

```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

```powershell
# Windows (PowerShell)
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

> **Windows:** if activation is blocked, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`
> once. `grpcio`, `xxhash` and `ormsgpack` are pinned to older versions because Smart App Control
> blocks the DLLs in newer ones.

### 4. Configure

```bash
cp .env.example .env
```

| Setting | What to put |
|---|---|
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` | the `xoxb-` and `xapp-` tokens |
| `BUGS_CHANNEL_ID`, `APPROVAL_CHANNEL_ID` | the two channel IDs |
| `APPROVER_USER_IDS` | approvers' member IDs, comma-separated |
| `JIRA_BASE_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT_KEY` | your Jira site, login and project |
| `GOOGLE_API_KEY` *or* `GOOGLE_API_KEYS` | one key, or several comma-separated |
| `LLM_MODEL` | e.g. `gemini-3.5-flash-lite` |
| *optional:* `DEDUPE_MODE`, `MAX_TOOL_CALLS`, `DUPLICATE_DISTANCE_CUTOFF`, timeouts, retries | defaults in `triagebot/config.py` |

A missing required setting stops the program with `Missing required setting <NAME> in .env`.
`.env` is git-ignored.

Check: `python -c "from triagebot import config; print(config.JIRA_PROJECT_KEY)"` prints your key.

### 5. Sample data and search index

```bash
python scripts/seed_jira.py        # 20 sample bugs, incl. 3 near-duplicate pairs (safe to re-run)
python scripts/rebuild_index.py    # Jira → Chroma; prints "indexed 20 issues"
```

The first index build downloads a small embedding model (~80 MB). `indexed 0 issues` with a non-empty
project means wrong Jira credentials: Jira returns an empty list, not an error.

## Running

```bash
pytest -q                            # 67 tests, all fakes: no .env or API quota needed
python cli.py                        # the workflow in the terminal (--resume <thread_ts> to continue)
python app.py                        # the Slack bot; wait for "Bolt app is running!"
```

- Agent mode: set `DEDUPE_MODE=agent` in `.env`, then try "Getting PAY-4002 every time I try to buy
  the yearly plan".
- Invite the bot to both channels (`/invite @TriageBot`). If it does nothing: an `ignoring message`
  log line means it skipped the message on purpose; no line means Slack never delivered it.

**Evaluation** (needs the dataset, see [eval/README.md](eval/README.md); never contacts Slack or Jira):

```bash
python eval/prepare.py                         # once: frozen sets + eval index (no LLM)
python eval/run_eval.py vector --set tuning    # pick the vector threshold (no LLM)
python eval/run_eval.py vector|simple|agent    # TEST set; re-run to resume
python eval/run_eval.py report                 # the table, report.txt, errors.csv (no LLM)
```

## Design decisions

- **The reporter confirms duplicates, the bot doesn't link them itself.** A wrong link silently loses
  a bug; a missed duplicate only creates an extra ticket that is easy to merge.
- **The LLM extracts, code decides.** Missing details, questions, labels, routing and the duplicate
  cutoff are plain code; every LLM call uses Pydantic structured output.
- **Creating a ticket is its own node.** The new key is saved right away, so a failed Slack
  announcement is retried without creating a second ticket.
- **The agent's cap lives in code.** A prompt can ask the model to stop; only code can make it.
