"""Phase 7, step 2: run the duplicate-detection methods on the frozen queries, save every result, report.

  python eval/run_eval.py vector [--set test|tuning]            no LLM calls (vector search only)
  python eval/run_eval.py simple [--set test|tuning] [--final]  Phase 3 method: vector search + LLM judge
  python eval/run_eval.py agent  [--set test|tuning] [--final]  Phase 6 method: the LLM picks its searches
  python eval/run_eval.py report [--run-id ID]                  tables + errors.csv; never calls the LLM

Every finished query is appended to eval/results/results.jsonl at once, so a stop (rate limit, crash,
Ctrl+C, a new day) never loses work: running the same command again continues where it stopped.
The real bot code does the work; this file only points it at the eval data. See eval/README.md.
"""

import argparse
import csv
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# This file lives in eval/, but the triagebot package lives in the project folder one level up.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402  (imported after the sys.path line on purpose)
from langchain_core.callbacks import get_usage_metadata_callback  # noqa: E402
from rank_bm25 import BM25Okapi  # noqa: E402

from triagebot import config  # noqa: E402
from triagebot.services import jira_client  # noqa: E402
from triagebot.services import llm  # noqa: E402
from triagebot.services import prompts  # noqa: E402
from triagebot.services import search_index  # noqa: E402
from triagebot.services import slack_ui  # noqa: E402
from triagebot.workflow import graph  # noqa: E402

DATA_DIR = ROOT / "eval" / "data"
FROZEN_FILES = {"index": DATA_DIR / "index.json", "test": DATA_DIR / "queries_test.json",
                "tuning": DATA_DIR / "queries_tuning.json"}
EVAL_CHROMA_PATH = DATA_DIR / "chroma"
RESULTS_DIR = ROOT / "eval" / "results"
RESULTS_FILE = RESULTS_DIR / "results.jsonl"
BACKUP_DIR = RESULTS_DIR / "backups"
PROGRESS_FILE = RESULTS_DIR / "progress.md"
ERRORS_FILE = RESULTS_DIR / "errors.csv"
REPORT_FILE = RESULTS_DIR / "report.txt"

METHODS = ["vector", "simple", "agent"]
SETS = ["test", "tuning"]
EVAL_HARNESS_VERSION = 1  # bump by hand whenever this file changes HOW queries are run (not how they are reported)
VECTOR_TOP_K = 5
THRESHOLDS = [round(0.20 + 0.05 * step, 2) for step in range(13)]  # 0.20, 0.25, ..., 0.80
DEFAULT_PAUSE_SECONDS = 4
RATE_LIMIT_WAIT_SECONDS = 65  # per-minute limits reset within a minute
SHORT_TEXT_CHARS = 300


# --- Frozen inputs and the run manifest ---

def load_frozen():
    """Load index.json, queries_test.json and queries_tuning.json, written once by eval/prepare.py."""
    missing = [str(path) for path in FROZEN_FILES.values() if not path.exists()]
    if missing:
        sys.exit("Missing frozen inputs: " + ", ".join(missing) + "\nRun python eval/prepare.py first.")
    return {name: json.loads(path.read_text(encoding="utf-8")) for name, path in FROZEN_FILES.items()}


def normalized_bytes(path):
    """A file's bytes with Windows line endings turned into "\\n", so a git checkout can't change a hash."""
    return path.read_bytes().replace(b"\r\n", b"\n")


def sha256_of_files(paths):
    """One SHA-256 over several files (their names and contents), in a fixed order."""
    digest = hashlib.sha256()
    for path in sorted(paths):
        try:
            name = path.relative_to(ROOT).as_posix()  # e.g. "triagebot/services/llm.py"
        except ValueError:
            name = path.name  # a file outside the project (only in tests)
        digest.update(name.encode() + b"\0" + normalized_bytes(path))
    return digest.hexdigest()


def prompts_sha256():
    """SHA-256 of every prompt text and the agent's tool descriptions, as the model actually gets them."""
    texts = [getattr(prompts, name) for name in sorted(dir(prompts)) if name.endswith("_PROMPT")]
    texts.append(json.dumps(llm.SEARCH_TOOLS, sort_keys=True))
    return hashlib.sha256("\n\0\n".join(texts).encode()).hexdigest()


def git_info():
    """The current git commit and whether there are uncommitted changes (saved for reference only)."""
    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        changes = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
        return commit or "unknown", bool(changes.strip())
    except OSError:
        return "unknown", None


def build_manifest(frozen):
    """Describe everything that can change the results; run_id is a hash of exactly that."""
    hashed = {
        "dataset": frozen["index"]["dataset"],
        "dataset_sha256": frozen["index"]["dataset_sha256"],
        "seed": frozen["index"]["seed"],
        "frozen_inputs_sha256": sha256_of_files(list(FROZEN_FILES.values())),
        "set_sizes": {name: len(frozen[name]["items"]) for name in ["index", "test", "tuning"]},
        "model": config.LLM_MODEL,
        "dedupe_mode_per_method": {"vector": None, "simple": "simple", "agent": "agent"},
        "max_tool_calls": config.MAX_TOOL_CALLS,
        "duplicate_distance_cutoff": config.DUPLICATE_DISTANCE_CUTOFF,
        "duplicate_candidates": config.DUPLICATE_CANDIDATES,
        "vector_top_k": VECTOR_TOP_K,
        "prompts_sha256": prompts_sha256(),
        "code_sha256": sha256_of_files(list((ROOT / "triagebot").rglob("*.py"))),
        "harness_version": EVAL_HARNESS_VERSION,
    }
    run_id = hashlib.sha256(json.dumps(hashed, sort_keys=True).encode()).hexdigest()[:12]
    commit, dirty = git_info()
    # Git info is NOT part of run_id: committing docs or tests must not restart a days-long eval.
    return {"run_id": run_id, **hashed, "git_commit": commit, "git_dirty": dirty,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def save_manifest(manifest):
    """Write the manifest for a new run_id; an existing one is never changed."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"manifest_{manifest['run_id']}.json"
    if path.exists():
        return
    others = sorted(p.stem.replace("manifest_", "") for p in RESULTS_DIR.glob("manifest_*.json"))
    path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    if others:
        print(f"NOTE: settings, prompts, code or inputs changed, so this is a NEW run_id {manifest['run_id']}.")
        print(f"      Rows of earlier runs ({', '.join(others)}) are kept but never mixed into this one.")


# --- The results file (append-only) ---

def read_results():
    """Read every saved row. A broken line (e.g. a crash in the middle of writing it) is skipped."""
    if not RESULTS_FILE.exists():
        return []
    rows = []
    for line in RESULTS_FILE.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # half-written or empty line
    return rows


def latest_rows(rows, run_id):
    """The current row of every (method, query) in this run: the last one saved wins."""
    latest = {}
    for row in rows:
        if row.get("run_id") == run_id:
            latest[(row["method"], row["query_id"])] = row
    return latest


def append_row(row):
    """Add one row to the end of results.jsonl and force it onto the disk before going on."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    needs_newline = False
    if RESULTS_FILE.exists() and RESULTS_FILE.stat().st_size > 0:
        with open(RESULTS_FILE, "rb") as file:
            file.seek(-1, os.SEEK_END)
            needs_newline = file.read(1) != b"\n"  # a crash left a half line: don't glue onto it
    with open(RESULTS_FILE, "a", encoding="utf-8") as file:
        if needs_newline:
            file.write("\n")
        file.write(json.dumps(row, ensure_ascii=False) + "\n")
        file.flush()
        os.fsync(file.fileno())


def backup_results():
    """Copy results.jsonl into eval/results/backups/ before a session, so a bug can't destroy days of work."""
    if RESULTS_FILE.exists():
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(RESULTS_FILE, BACKUP_DIR / f"results_{stamp}.jsonl")


def error_text(error):
    """An error as short text for the results file, with any API key hidden."""
    if error is None:
        return None
    text = f"{type(error).__name__}: " + " ".join(str(error).split())
    for key in config.GOOGLE_API_KEYS:
        text = text.replace(key, "[key hidden]")
    return text[:500]


# --- Pointing the real bot code at the eval data ---

def bm25_words(text):
    """Split text into lowercase words for BM25; a code like "PAY-4002" stays one word."""
    return re.findall(r"\w+(?:-\w+)*", text.lower())


def make_bm25_search(index_items):
    """Return a search_text(text, max_results=None) that works like Jira's keyword search, over the eval index."""
    words_per_report = [bm25_words(item["title"] + " " + item["description"]) for item in index_items]
    bm25 = BM25Okapi(words_per_report)
    word_sets = [set(words) for words in words_per_report]

    def search_text(text, max_results=None):
        """Index reports containing EVERY query word (like Jira), best BM25 score first."""
        query_words = bm25_words(text)
        if not query_words:
            return []
        scores = bm25.get_scores(query_words)
        matching = [i for i, words in enumerate(word_sets) if all(word in words for word in query_words)]
        matching.sort(key=lambda i: scores[i], reverse=True)
        if max_results is not None:
            matching = matching[:max_results]
        return [{"key": index_items[i]["key"], "summary": index_items[i]["title"],
                 "description": index_items[i]["description"], "status": index_items[i]["status"]} for i in matching]

    return search_text


def refuse_jira(request):
    """Stands in for Jira during the eval: the eval must never reach the real Jira."""
    raise RuntimeError("The eval must never call the real Jira")


# What the wrappers below saw during the current query.
_recorded = {"judge": [], "agent_steps": []}


def install_harness(index_items):
    """Swap a few functions (like the tests' monkeypatch) so the REAL bot code runs on the eval data."""
    config.CHROMA_PATH = str(EVAL_CHROMA_PATH)  # vector search uses the eval index, never data/chroma
    jira_client.search_text = make_bm25_search(index_items)  # the agent's keyword tool searches the eval index
    jira_client._http = httpx.Client(base_url=config.JIRA_BASE_URL, transport=httpx.MockTransport(refuse_jira))
    real_judge, real_agent_step = llm.judge_duplicate, llm.agent_step

    def recorded_judge(report_text, candidates):
        """The real judge, plus a note of the candidates it saw and its verdict."""
        verdict = real_judge(report_text, candidates)
        _recorded["judge"].append({"candidates": [c["key"] for c in candidates], "verdict": verdict.model_dump()})
        return verdict

    def recorded_agent_step(messages):
        """The real agent step, plus a note of the searches it asked for."""
        reply = real_agent_step(messages)
        searches = [{"tool": call["name"], "query": call["args"].get("query")} for call in reply.tool_calls]
        _recorded["agent_steps"].append({"searches": searches, "text": reply.text})
        return reply

    llm.judge_duplicate = recorded_judge
    llm.agent_step = recorded_agent_step


def run_query(method, query):
    """Run one query through one method and return its result fields."""
    if method == "vector":
        matches = search_index.search_similar(query["text"], k=VECTOR_TOP_K)
        candidates = [{"key": m["key"], "distance": round(m["distance"], 4)} for m in matches]
        return {"predicted_key": None, "candidates": candidates, "raw_llm_output": None, "llm_calls": 0, "tokens": 0}
    config.DEDUPE_MODE = method  # "simple" or "agent": exactly what find_duplicate checks
    _recorded["judge"].clear()
    _recorded["agent_steps"].clear()
    with get_usage_metadata_callback() as usage:
        result = graph.find_duplicate({"thread_ts": f"eval-{query['key']}", "messages": [query["text"]]})
    duplicate = result["duplicate"]  # already checked by the bot: the key must be one of the candidates
    judged = _recorded["judge"][-1] if _recorded["judge"] else None
    return {
        "predicted_key": duplicate["key"] if duplicate else None,
        "candidates": [{"key": key} for key in judged["candidates"]] if judged else [],
        "raw_llm_output": {"judge": judged["verdict"] if judged else None,
                           "agent_steps": list(_recorded["agent_steps"])},
        "llm_calls": len(_recorded["judge"]) + len(_recorded["agent_steps"]),
        "tokens": sum(item.get("total_tokens", 0) for item in usage.usage_metadata.values()),
    }


# --- Running a session ---

def is_correct(query, predicted_key):
    """A duplicate is right only with a correct key; a non-duplicate is right only if nothing was flagged."""
    if query["is_duplicate"]:
        return predicted_key in query["correct_keys"]
    return predicted_key is None


def make_row(run_id, method, set_name, query, status, fields, error, seconds):
    """Everything saved about one (method, query) attempt."""
    fields = fields or {}
    return {
        "run_id": run_id, "method": method, "set": set_name, "query_id": query["key"],
        "query_text": query["text"], "is_duplicate": query["is_duplicate"], "correct_keys": query["correct_keys"],
        "predicted_key": fields.get("predicted_key"), "candidates": fields.get("candidates", []),
        "raw_llm_output": fields.get("raw_llm_output"), "latency_seconds": round(seconds, 3),
        "llm_calls": fields.get("llm_calls", 0), "tokens": fields.get("tokens", 0),
        "status": status, "error": error_text(error),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "text_mentions_original": query["text_mentions_original"],
    }


def progress_line(number, total, method, query, status, fields, error, seconds):
    """One line per query, e.g. "[12/100] JDT-6294 (duplicate) -> JDT-6160 OK  2 calls, 3.1s"."""
    start = f"[{number}/{total}] {query['key']} ({'duplicate' if query['is_duplicate'] else 'not a duplicate'})"
    if status != "done":
        return f"{start} -> {status.upper()}: {error_text(error)[:150]}"
    if method == "vector":
        top = fields["candidates"][0] if fields["candidates"] else None
        top_text = f"top-1 {top['key']} ({top['distance']:.3f})" if top else "no results"
        found = any(c["key"] in query["correct_keys"] for c in fields["candidates"])
        found_text = ("yes" if found else "no") if query["is_duplicate"] else "-"
        return f"{start} -> {top_text} | correct report in top {VECTOR_TOP_K}: {found_text}  {seconds:.1f}s"
    verdict = "OK" if is_correct(query, fields["predicted_key"]) else "WRONG"
    return f"{start} -> {fields['predicted_key'] or 'no duplicate'} {verdict}  {fields['llm_calls']} calls, {seconds:.1f}s"


def try_query(method, query):
    """Run one query once; return (fields, error, seconds). Errors are returned, not raised; Ctrl+C still stops."""
    start = time.monotonic()
    try:
        return run_query(method, query), None, time.monotonic() - start
    except Exception as error:  # every failure is saved with its message (pending, or failed in --final)
        return None, error, time.monotonic() - start


def run_session(method, set_name, queries, run_id, final=False, pause=DEFAULT_PAUSE_SECONDS):
    """Run every query of one method and set that isn't finished yet, saving each result at once."""
    latest = latest_rows(read_results(), run_id)
    todo = [q for q in queries if latest.get((method, q["key"]), {}).get("status") not in ("done", "failed")]
    kind = "final pass: what still fails becomes 'failed'" if final else "rows that fail stay 'pending'"
    print(f"{method} on {set_name}: {len(queries) - len(todo)} finished, {len(todo)} to run ({kind})")
    if not todo:
        return "nothing to do"
    backup_results()
    try:
        for number, query in enumerate(todo, start=1):
            fields, error, seconds = try_query(method, query)
            if error is not None and llm.is_rate_limited(error):
                print(f"  every API key is rate-limited: waiting {RATE_LIMIT_WAIT_SECONDS} s once, then trying again...")
                time.sleep(RATE_LIMIT_WAIT_SECONDS)
                fields, error, seconds = try_query(method, query)
                if error is not None and llm.is_rate_limited(error):
                    append_row(make_row(run_id, method, set_name, query, "pending", None, error, seconds))
                    print(slack_ui.rate_limited_text(error))
                    print("The daily quota looks used up. Nothing is lost: run the same command again after it resets.")
                    return "quota"
            if error is None:
                status = "done"
            elif final:
                status = "failed"
            else:
                status = "pending"
            append_row(make_row(run_id, method, set_name, query, status, fields, error, seconds))
            print(progress_line(number, len(todo), method, query, status, fields, error, seconds))
            if method != "vector" and pause and number < len(todo):
                time.sleep(pause)  # stay under the per-minute limit
    except KeyboardInterrupt:
        print("\nStopped with Ctrl+C. Everything finished so far is saved: run the same command to continue.")
        return "stopped"
    return "finished"


def status_counts(latest, method, queries):
    """How many queries of a method are done / pending / failed (no row yet = pending)."""
    counts = {"done": 0, "pending": 0, "failed": 0}
    for query in queries:
        counts[latest.get((method, query["key"]), {}).get("status", "pending")] += 1
    return counts


def write_progress(run_id, frozen):
    """Update eval/results/progress.md with done / pending / failed per method and set, and print it."""
    latest = latest_rows(read_results(), run_id)
    lines = ["# Eval progress", "", f"run_id: {run_id}",
             f"last updated: {datetime.now().strftime('%Y-%m-%d %H:%M')}", "",
             "| method | set | done | pending | failed | total |", "|---|---|---|---|---|---|"]
    for method in METHODS:
        for set_name in SETS:
            queries = frozen[set_name]["items"]
            counts = status_counts(latest, method, queries)
            lines.append(f"| {method} | {set_name} | {counts['done']} | {counts['pending']} | {counts['failed']} | {len(queries)} |")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    PROGRESS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n" + "\n".join(lines[5:]))


# --- Scoring (reads saved rows only; never calls the LLM) ---

def predictions_for(method, rows_by_query, threshold=None):
    """{query_id: predicted key or None}. Vector-only flags its top-1 result if it is closer than the threshold."""
    predicted = {}
    for query_id, row in rows_by_query.items():
        if method == "vector":
            top = row["candidates"][0] if row["candidates"] else None
            predicted[query_id] = top["key"] if top and top["distance"] < threshold else None
        else:
            predicted[query_id] = row["predicted_key"]
    return predicted


def count_outcomes(queries, rows_by_query, predicted):
    """TP, FP, WK, FN, TN, failed, pending. Failed duplicate -> FN, failed non-duplicate -> FP; pending is skipped."""
    counts = {"TP": 0, "FP": 0, "WK": 0, "FN": 0, "TN": 0, "failed": 0, "pending": 0}
    for query in queries:
        status = rows_by_query.get(query["key"], {}).get("status", "pending")
        if status == "pending":
            counts["pending"] += 1
            continue
        if status == "failed":
            counts["failed"] += 1
            counts["FN" if query["is_duplicate"] else "FP"] += 1
            continue
        guess = predicted[query["key"]]
        if query["is_duplicate"]:
            if guess is None:
                counts["FN"] += 1
            elif guess in query["correct_keys"]:
                counts["TP"] += 1
            else:
                counts["WK"] += 1  # flagged, but with the wrong key: a false alarm AND a miss
        else:
            counts["TN" if guess is None else "FP"] += 1
    return counts


def wilson_interval(successes, total, z=1.96):
    """95% Wilson interval for a proportion: honest error bars for small samples. None if total is 0."""
    if total == 0:
        return None
    p = successes / total
    centre = (p + z * z / (2 * total)) / (1 + z * z / total)
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return max(0.0, centre - margin), min(1.0, centre + margin)


def metrics(counts):
    """Precision, recall and F1 from the counts, with Wilson intervals for precision and recall."""
    flagged = counts["TP"] + counts["FP"] + counts["WK"]
    duplicates = counts["TP"] + counts["WK"] + counts["FN"]
    precision = counts["TP"] / flagged if flagged else None
    recall = counts["TP"] / duplicates if duplicates else None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else 0.0
    return {"precision": precision, "precision_ci": wilson_interval(counts["TP"], flagged),
            "recall": recall, "recall_ci": wilson_interval(counts["TP"], duplicates), "f1": f1}


def search_recall(queries, rows_by_query):
    """(found, total): duplicate queries whose correct report was among the candidates the search produced."""
    found = total = 0
    for query in queries:
        row = rows_by_query.get(query["key"])
        if query["is_duplicate"] and row and row["status"] == "done":
            total += 1
            found += any(c["key"] in query["correct_keys"] for c in row["candidates"])
    return found, total


def averages(queries, rows_by_query):
    """Average latency, LLM calls and tokens per done query."""
    done = [rows_by_query[q["key"]] for q in queries if rows_by_query.get(q["key"], {}).get("status") == "done"]
    if not done:
        return None, None, None
    return (sum(r["latency_seconds"] for r in done) / len(done), sum(r["llm_calls"] for r in done) / len(done),
            sum(r["tokens"] for r in done) / len(done))


def threshold_sweep(tuning_queries, vector_rows):
    """Vector-only on the TUNING set at every threshold; return (best threshold by F1, the sweep rows)."""
    sweep, best = [], None
    duplicates = [q for q in tuning_queries if q["is_duplicate"]]
    non_duplicates = [q for q in tuning_queries if not q["is_duplicate"]]
    for threshold in THRESHOLDS:
        scores = metrics(count_outcomes(tuning_queries, vector_rows, predictions_for("vector", vector_rows, threshold)))
        # For DUPLICATE_DISTANCE_CUTOFF: how many duplicates keep their original as a candidate under this
        # cutoff, and how many non-duplicates would still cost a judge call.
        kept = sum(1 for q in duplicates if q["key"] in vector_rows and any(
            c["key"] in q["correct_keys"] and c["distance"] < threshold for c in vector_rows[q["key"]]["candidates"]))
        judged = sum(1 for q in non_duplicates if q["key"] in vector_rows and any(
            c["distance"] < threshold for c in vector_rows[q["key"]]["candidates"]))
        sweep.append({"threshold": threshold, **scores, "originals_kept": kept, "duplicates": len(duplicates),
                      "non_duplicates_judged": judged, "non_duplicates": len(non_duplicates)})
        if best is None or scores["f1"] > best["f1"]:
            best = sweep[-1]
    return best["threshold"], sweep


# --- The report and errors.csv ---

def fmt(value):
    """A number with 2 decimals, or "-" when it can't be computed."""
    return "-" if value is None else f"{value:.2f}"


def fmt_ci(interval):
    """A 95% interval as " [low-high]"."""
    return "" if interval is None else f" [{interval[0]:.2f}-{interval[1]:.2f}]"


def rows_by_query_for(latest, method, queries):
    """{query_id: current row} for one method, only for these queries."""
    return {q["key"]: latest[(method, q["key"])] for q in queries if (method, q["key"]) in latest}


def write_errors(frozen, latest, threshold):
    """Write EVERY wrong answer and failed row, of both sets, to errors.csv; return how many."""
    titles = {item["key"]: item["title"] for item in frozen["index"]["items"]}
    out = []
    for set_name in SETS:
        queries = frozen[set_name]["items"]
        for method in METHODS:
            if method == "vector" and threshold is None:
                continue
            by_query = rows_by_query_for(latest, method, queries)
            predicted = predictions_for(method, by_query, threshold)
            for query in queries:
                row = by_query.get(query["key"])
                if row is None or row["status"] == "pending":
                    continue
                guess = predicted.get(query["key"])
                if row["status"] == "done" and is_correct(query, guess):
                    continue
                found = "-"
                if query["is_duplicate"] and row["status"] == "done":
                    found = "yes" if any(c["key"] in query["correct_keys"] for c in row["candidates"]) else "no"
                out.append({
                    "set": set_name,
                    "method": f"vector (threshold {threshold})" if method == "vector" else method,
                    "query_key": query["key"], "query_title": query["title"],
                    "expected": ("duplicate of " + ", ".join(query["correct_keys"])) if query["is_duplicate"]
                    else "not a duplicate",
                    "predicted": guess or "not a duplicate", "predicted_title": titles.get(guess, "") if guess else "",
                    "original_found_by_search": found, "status": row["status"],
                    "query_text_short": " ".join(query["text"].split())[:SHORT_TEXT_CHARS],
                })
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    columns = ["set", "method", "query_key", "query_title", "expected", "predicted", "predicted_title",
               "original_found_by_search", "status", "query_text_short"]
    with open(ERRORS_FILE, "w", encoding="utf-8-sig", newline="") as file:  # utf-8-sig: Excel shows it right
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(out)
    return len(out)


def report(frozen, run_id=None):
    """Print the comparison table for the TEST set, write report.txt and errors.csv. Never calls the LLM."""
    run_id = run_id or build_manifest(frozen)["run_id"]
    rows = read_results()
    latest = latest_rows(rows, run_id)
    if not latest:
        saved = sorted({row["run_id"] for row in rows})
        hint = f" Saved runs: {', '.join(saved)} (pick one with --run-id)." if saved else " Run a method first."
        print(f"No saved results for run_id {run_id}.{hint}")
        return
    test, tuning = frozen["test"]["items"], frozen["tuning"]["items"]
    lines = [f"TriageBot duplicate detection - evaluation report (run_id {run_id})",
             f"Dataset: {frozen['index']['dataset']}, seed {frozen['index']['seed']}, index {len(frozen['index']['items'])} "
             f"reports, TEST {len(test)} queries, TUNING {len(tuning)} queries.", ""]

    threshold = None
    tuning_vector = rows_by_query_for(latest, "vector", tuning)
    if tuning_vector:
        threshold, sweep = threshold_sweep(tuning, tuning_vector)
        lines.append("Vector-only threshold sweep on the TUNING set (never on TEST):")
        lines.append("  threshold  precision  recall   F1    originals kept as candidates   non-duplicates sent to the judge")
        for s in sweep:
            lines.append(f"  {s['threshold']:.2f}       {fmt(s['precision']):9}  {fmt(s['recall']):7}  {s['f1']:.2f}"
                         f"  {s['originals_kept']}/{s['duplicates']:<28} {s['non_duplicates_judged']}/{s['non_duplicates']}")
        lines.append(f"  -> best vector-only threshold on TUNING: {threshold:.2f} (used for vector-only on TEST below).")
        lines.append(f"     For DUPLICATE_DISTANCE_CUTOFF (now {config.DUPLICATE_DISTANCE_CUTOFF}), use the last two "
                     "columns: keep most originals while sending few non-duplicates to the judge.")
    else:
        lines.append("Vector-only: run `python eval/run_eval.py vector --set tuning` first (it picks the threshold).")
    lines.append("")

    counts_lines = ["Counts on the TEST set (WK = flagged with the wrong key; failed rows count as wrong):",
                    f"  {'method':18} {'TP':>3} {'FP':>3} {'WK':>3} {'FN':>3} {'TN':>3} {'failed':>7} {'pending':>8}"]
    metric_lines = ["Metrics on the TEST set:",
                    f"  {'method':18} {'precision [95% CI]':20} {'recall [95% CI]':20} {'F1':>5} {'recall@5':>9}"
                    f" {'latency':>8} {'LLM calls':>10} {'tokens':>7}"]
    any_pending = False
    for method in METHODS:
        if method == "vector" and threshold is None:
            continue
        by_query = rows_by_query_for(latest, method, test)
        if not by_query:
            counts_lines.append(f"  {method:18} (not run yet)")
            continue
        label = f"vector (t={threshold:.2f})" if method == "vector" else method
        counts = count_outcomes(test, by_query, predictions_for(method, by_query, threshold))
        scores = metrics(counts)
        found, total = search_recall(test, by_query)
        latency, calls, tokens = averages(test, by_query)
        any_pending = any_pending or counts["pending"] > 0
        counts_lines.append(f"  {label:18} {counts['TP']:>3} {counts['FP']:>3} {counts['WK']:>3} {counts['FN']:>3}"
                            f" {counts['TN']:>3} {counts['failed']:>7} {counts['pending']:>8}")
        recall5 = f"{found}/{total}" if total else "-"
        metric_lines.append(f"  {label:18} {fmt(scores['precision']) + fmt_ci(scores['precision_ci']):20}"
                            f" {fmt(scores['recall']) + fmt_ci(scores['recall_ci']):20} {scores['f1']:>5.2f}"
                            f" {recall5:>9} {fmt(latency) + 's':>8} {fmt(calls):>10} {fmt(tokens):>7}")
    lines += counts_lines + [""] + metric_lines + [""]
    lines.append("recall@5 = the correct report was found by the search at all (vector: in the top 5; simple: among "
                 "the candidates under the cutoff; agent: among everything it found).")
    lines.append("WARNING: about 100 TEST queries is a small sample. Look at the 95% intervals: a gap of a few points "
                 "between methods is NOT a real difference.")
    if any_pending:
        lines.append("WARNING: some TEST rows are still pending, so these numbers are incomplete.")
    flagged = sum(1 for q in test if q["text_mentions_original"])
    lines.append(f"{flagged} TEST queries name their original's bug number in their own text (kept, as the rules say).")
    lines.append(f"errors.csv: {write_errors(frozen, latest, threshold)} wrong or failed rows (both sets, all methods). "
                 "Ideas for changes must come from TUNING rows only.")
    text = "\n".join(lines)
    REPORT_FILE.write_text(text + "\n", encoding="utf-8")
    print(text)


def main():
    """Run one method on one query set (resuming automatically), or print the report."""
    sys.stdout.reconfigure(encoding="utf-8")  # emoji and arrows print even when output goes to a file
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Evaluate TriageBot's duplicate detection.")
    parser.add_argument("command", choices=METHODS + ["report"])
    parser.add_argument("--set", choices=SETS, default="test", help="which frozen query set to run (default: test)")
    parser.add_argument("--final", action="store_true", help="last retry pass: rows that still fail become 'failed'")
    parser.add_argument("--pause", type=float, default=DEFAULT_PAUSE_SECONDS, help="seconds between LLM queries")
    parser.add_argument("--run-id", help="report: show this run instead of the current one")
    args = parser.parse_args()

    frozen = load_frozen()
    if args.command == "report":
        report(frozen, args.run_id)
        return
    if not EVAL_CHROMA_PATH.exists():
        sys.exit("The eval index (eval/data/chroma) is missing. Run python eval/prepare.py first.")
    manifest = build_manifest(frozen)
    save_manifest(manifest)
    install_harness(frozen["index"]["items"])
    # Make sure the eval index is complete before spending any quota (an interrupted prepare leaves it short).
    indexed = search_index._collection().count()
    if indexed != len(frozen["index"]["items"]):
        sys.exit(f"The eval index has {indexed} of {len(frozen['index']['items'])} reports. Run python eval/prepare.py again.")
    print(f"run_id {manifest['run_id']} | model {config.LLM_MODEL} | {len(config.GOOGLE_API_KEYS)} API key(s)")
    run_session(args.command, args.set, frozen[args.set]["items"], manifest["run_id"], args.final, args.pause)
    write_progress(manifest["run_id"], frozen)


if __name__ == "__main__":
    main()
