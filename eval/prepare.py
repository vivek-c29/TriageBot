"""Phase 7, step 1: build the frozen evaluation inputs from the Eclipse JDT dataset. No LLM calls.

Run from the project folder:  python eval/prepare.py            (reuses frozen files if they exist)
                              python eval/prepare.py --rebuild  (throws them away: also a new run_id)

It writes eval/data/index.json, queries_test.json and queries_tuning.json ONCE, then puts the index
reports into a separate Chroma folder (eval/data/chroma). The real index in data/chroma is never touched.
See eval/README.md for the rules behind every choice here.
"""

import argparse
import csv
import hashlib
import json
import logging
import random
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

# This file lives in eval/, but the triagebot package lives in the project folder one level up.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from triagebot import config  # noqa: E402  (imported after the sys.path line on purpose)
from triagebot.services import search_index  # noqa: E402

DATA_DIR = ROOT / "eval" / "data"
CSV_PATH = DATA_DIR / "eclipse_jdt.csv"
INDEX_FILE = DATA_DIR / "index.json"
TEST_FILE = DATA_DIR / "queries_test.json"
TUNING_FILE = DATA_DIR / "queries_tuning.json"
EVAL_CHROMA_PATH = DATA_DIR / "chroma"

# Fixed BEFORE anything was run, and never changed after seeing results (honesty rule).
DATASET_NAME = "logpai/bughub Eclipse JDT (JDT/eclipse_jdt.csv)"
SEED = 42
DUPLICATES_PER_SET = 50
NON_DUPLICATES_PER_SET = 50
INDEX_SIZE = 1000
MAX_DESCRIPTION_CHARS = 1500
KEY_PREFIX = "JDT-"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S %z"  # e.g. "2001-10-10 22:14:00 -0400"


# --- Reading the dataset ---

def file_sha256(path):
    """Return the SHA-256 of a file: the dataset "version", so we notice if the file ever changes."""
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def to_key(issue_id):
    """Turn a dataset id like "1663" or "1663.0" into a Jira-like key, e.g. "JDT-1663"."""
    return KEY_PREFIX + issue_id.strip().split(".")[0]


def read_reports(csv_path):
    """Read the CSV into simple dicts: key, title, description (cut), status, created, duplicate_of."""
    csv.field_size_limit(10**9)  # some descriptions are very long
    reports = []
    with open(csv_path, encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            duplicated_issue = row["Duplicated_issue"].strip()
            reports.append({
                "key": to_key(row["Issue_id"]),
                "title": row["Title"].strip(),
                "description": row["Description"][:MAX_DESCRIPTION_CHARS],
                "status": row["Status"].strip(),
                "created": datetime.strptime(row["Created_time"].strip(), TIME_FORMAT),
                # Used only here, to build the answers. It never goes into the index or a prompt.
                "duplicate_of": to_key(duplicated_issue) if duplicated_issue else None,
            })
    return reports


def key_number(key):
    """The number in a key, for sorting: "JDT-1663" -> 1663."""
    return int(key[len(KEY_PREFIX):])


# --- Duplicate groups ---

def find_root(key, by_key):
    """Follow "duplicate of" links from a report to the end of the chain (the root of its group)."""
    seen = set()
    while key not in seen:
        seen.add(key)
        target = by_key[key]["duplicate_of"]
        if target is None or target not in by_key:
            return key  # no link, or the original is missing from the file
        key = target
    return key  # a loop of links (A -> B -> A): stop where it started repeating


def group_members(reports, by_key):
    """Return {root key: [reports in that group]} for every report."""
    groups = {}
    for report in reports:
        groups.setdefault(find_root(report["key"], by_key), []).append(report)
    return groups


def mentions_any_number(text, keys):
    """True if the text names one of these keys' numbers as a whole word, e.g. "see bug 6160"."""
    return any(re.search(rf"\b{key_number(key)}\b", text) for key in keys)


# --- Building the sets ---

def query_record(report, correct_keys):
    """A query as saved to disk: the text the bot sees, plus the true answer for scoring."""
    text = report["title"] + "\n" + report["description"]
    return {
        "key": report["key"],
        "title": report["title"],
        "text": text,
        "created": report["created"].isoformat(),
        "is_duplicate": bool(correct_keys),
        "correct_keys": correct_keys,  # any of these counts as a correct answer
        "text_mentions_original": mentions_any_number(text, correct_keys),
    }


def index_record(report):
    """An index report as saved to disk. No Resolution and no "duplicate of": nothing that leaks the label."""
    return {
        "key": report["key"],
        "title": report["title"],
        "description": report["description"],
        "status": report["status"],
        "created": report["created"].isoformat(),
    }


def build_sets(reports, seed=SEED, duplicates_per_set=DUPLICATES_PER_SET,
               non_duplicates_per_set=NON_DUPLICATES_PER_SET, index_size=INDEX_SIZE):
    """Pick the TEST and TUNING queries and the index with the seed; return (index, test, tuning)."""
    rng = random.Random(seed)
    by_key = {report["key"]: report for report in reports}
    groups = group_members(reports, by_key)
    root_of = {report["key"]: find_root(report["key"], by_key) for report in reports}
    pointed_to = {report["duplicate_of"] for report in reports if report["duplicate_of"]}
    in_order = sorted(reports, key=lambda report: key_number(report["key"]))  # same start order every time

    # Eligibility rules, fixed before sampling.
    eligible_duplicates = [
        report for report in in_order
        if report["duplicate_of"] in by_key and by_key[report["duplicate_of"]]["created"] < report["created"]
    ]
    eligible_non_duplicates = [
        report for report in in_order if report["duplicate_of"] is None and report["key"] not in pointed_to
    ]

    # Random duplicates, at most one per group (across BOTH sets), then random non-duplicates.
    rng.shuffle(eligible_duplicates)
    chosen_duplicates, used_roots = [], set()
    for report in eligible_duplicates:
        if root_of[report["key"]] not in used_roots:
            used_roots.add(root_of[report["key"]])
            chosen_duplicates.append(report)
        if len(chosen_duplicates) == 2 * duplicates_per_set:
            break
    chosen_non_duplicates = rng.sample(eligible_non_duplicates, 2 * non_duplicates_per_set)
    query_keys = {report["key"] for report in chosen_duplicates + chosen_non_duplicates}

    # The index: every OLDER member of each duplicate query's group (so its original is always there)...
    index_keys, excluded_keys, duplicate_records = set(), set(query_keys), []
    for report in chosen_duplicates:
        older = [m for m in groups[root_of[report["key"]]] if m["created"] < report["created"] and m["key"] not in query_keys]
        newer = [m for m in groups[root_of[report["key"]]] if m["created"] >= report["created"]]
        index_keys.update(m["key"] for m in older)
        excluded_keys.update(m["key"] for m in newer)  # newer reports would not exist yet in real life
        duplicate_records.append(query_record(report, sorted((m["key"] for m in older), key=key_number)))
    # ...then random other reports, never a query or a newer member of a query's group.
    pool = [r for r in in_order if r["key"] not in index_keys and r["key"] not in excluded_keys]
    fill = rng.sample(pool, max(0, index_size - len(index_keys)))
    index_keys.update(r["key"] for r in fill)

    index = [index_record(by_key[key]) for key in sorted(index_keys, key=key_number)]
    non_duplicate_records = [query_record(report, []) for report in chosen_non_duplicates]
    test = duplicate_records[:duplicates_per_set] + non_duplicate_records[:non_duplicates_per_set]
    tuning = duplicate_records[duplicates_per_set:] + non_duplicate_records[non_duplicates_per_set:]
    return index, test, tuning


# --- Frozen files ---

def write_json(path, content):
    """Write a JSON file, readable by people too."""
    path.write_text(json.dumps(content, indent=1, ensure_ascii=False), encoding="utf-8")


def load_or_build(csv_path=CSV_PATH, rebuild=False):
    """Load the frozen index and query sets, or build and write them if they don't exist (or --rebuild)."""
    files = [INDEX_FILE, TEST_FILE, TUNING_FILE]
    dataset_sha256 = file_sha256(csv_path)
    if all(path.exists() for path in files) and not rebuild:
        loaded = [json.loads(path.read_text(encoding="utf-8")) for path in files]
        if loaded[0]["dataset_sha256"] != dataset_sha256:
            print("WARNING: the CSV changed since the frozen files were made. The frozen files are kept as they are.")
        print("Frozen files already exist: reusing them (use --rebuild only if you really want new sets).")
        return loaded
    index, test, tuning = build_sets(read_reports(csv_path))
    about = {"dataset": DATASET_NAME, "dataset_sha256": dataset_sha256, "seed": SEED}
    contents = [
        {**about, "items": index},
        {**about, "set": "test", "items": test},
        {**about, "set": "tuning", "items": tuning},
    ]
    for path, content in zip(files, contents):
        write_json(path, content)
    return contents


def index_into_chroma(index_items):
    """Put the index reports into the separate eval Chroma folder (upsert, so a rerun just continues)."""
    config.CHROMA_PATH = str(EVAL_CHROMA_PATH)  # from here on, search_index uses the eval folder only
    for number, item in enumerate(index_items, start=1):
        search_index.add_issue(item["key"], item["title"], item["description"], item["status"])
        if number % 100 == 0 or number == len(index_items):
            print(f"  indexed {number}/{len(index_items)}")


def main():
    """Build (or reuse) the frozen eval inputs and the eval search index."""
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Build the frozen evaluation inputs (no LLM calls).")
    parser.add_argument("--rebuild", action="store_true", help="throw away the frozen files and build new ones")
    args = parser.parse_args()
    if not CSV_PATH.exists():
        sys.exit(f"Missing {CSV_PATH}. Download eclipse_jdt.csv from logpai/bughub (see eval/README.md).")
    if args.rebuild and EVAL_CHROMA_PATH.exists():
        shutil.rmtree(EVAL_CHROMA_PATH)  # the old index belongs to the old sets

    index, test, tuning = load_or_build(rebuild=args.rebuild)
    for name, content in [("test", test), ("tuning", tuning)]:
        items = content["items"]
        duplicates = sum(1 for item in items if item["is_duplicate"])
        flagged = sum(1 for item in items if item["text_mentions_original"])
        print(f"{name}: {duplicates} duplicates + {len(items) - duplicates} non-duplicates "
              f"({flagged} name their original's number in their own text)")
    print(f"index: {len(index['items'])} reports | seed {index['seed']} | dataset {index['dataset_sha256'][:12]}")
    print("Indexing into eval/data/chroma (local embeddings, takes a few minutes)...")
    index_into_chroma(index["items"])
    print("Done. Next: python eval/run_eval.py vector --set tuning")


if __name__ == "__main__":
    main()
