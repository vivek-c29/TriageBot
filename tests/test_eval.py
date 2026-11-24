"""Phase 7 tests: building the frozen sets, the BM25 search, scoring, resuming and the run_id. No network."""

import csv
import json

import pytest
from langchain_google_genai.chat_models import GoogleRateLimitError

from eval import prepare
from eval import run_eval

CSV_COLUMNS = ["Issue_id", "Priority", "Component", "Duplicated_issue", "Title", "Description", "Status",
               "Resolution", "Version", "Created_time", "Resolved_time"]


def report_row(issue_id, day, duplicate_of="", description="Some text", title=None):
    """One CSV row like the bughub file (Duplicated_issue looks like "101.0")."""
    return {
        "Issue_id": str(issue_id), "Priority": "P3", "Component": "Core",
        "Duplicated_issue": f"{duplicate_of}.0" if duplicate_of else "",
        "Title": title or f"Report {issue_id}", "Description": description, "Status": "RESOLVED",
        "Resolution": "DUPLICATE" if duplicate_of else "FIXED", "Version": "2.0",
        "Created_time": f"2001-01-{day:02d} 10:00:00 -0400", "Resolved_time": "2001-02-01 10:00:00 -0400",
    }


def small_dataset(tmp_path):
    """A tiny hand-made CSV with groups A-D (eligible), E and F (not eligible) and plain reports."""
    rows = [
        report_row(101, 1), report_row(102, 2, 101), report_row(103, 3, 102),          # A: chain 103 -> 102 -> 101
        report_row(201, 1), report_row(202, 4, 201), report_row(203, 6, 201),          # B: two duplicates of 201
        report_row(301, 2), report_row(302, 5, 301),                                   # C
        report_row(401, 3), report_row(402, 7, 401, description="Same as bug 401."),   # D: names its original
        report_row(501, 9), report_row(502, 8, 501),                                   # E: "original" is newer
        report_row(602, 8, 999),                                                       # F: original missing
        report_row(701, 1, description="x" * 2000),                                    # long description
    ] + [report_row(800 + n, 10 + n) for n in range(10)]                               # plain reports
    path = tmp_path / "small.csv"
    with open(path, "w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def build_small(path, seed=42):
    """Build sets with 2 + 2 queries per set and an index of 10."""
    reports = prepare.read_reports(path)
    return reports, prepare.build_sets(reports, seed=seed, duplicates_per_set=2, non_duplicates_per_set=2, index_size=10)


def test_build_sets_follows_the_rules(tmp_path):
    """Originals are older and in the index, no query is in the index, sets are disjoint, labels never leak."""
    reports, (index, test, tuning) = build_small(small_dataset(tmp_path))
    by_key = {r["key"]: r for r in reports}
    index_keys = {item["key"] for item in index}
    queries = test + tuning

    assert len(test) == 4 and len(tuning) == 4
    assert not {q["key"] for q in test} & {q["key"] for q in tuning}  # disjoint
    assert not {q["key"] for q in queries} & index_keys  # no query in the index
    duplicate_queries = [q for q in queries if q["is_duplicate"]]
    assert len(duplicate_queries) == 4
    # One per group: groups A, B, C and D each give exactly one query; E and F are not eligible.
    roots = {prepare.find_root(q["key"], by_key) for q in duplicate_queries}
    assert roots == {"JDT-101", "JDT-201", "JDT-301", "JDT-401"}
    for query in duplicate_queries:
        assert query["correct_keys"]
        for key in query["correct_keys"]:
            assert key in index_keys
            assert by_key[key]["created"] < by_key[query["key"]]["created"]  # always older
    # Newer members of a query's group never get into the index (e.g. 203 if 202 is the query).
    for query in duplicate_queries:
        group = prepare.find_root(query["key"], by_key)
        newer = [r["key"] for r in reports if prepare.find_root(r["key"], by_key) == group
                 and r["created"] >= by_key[query["key"]]["created"]]
        assert not set(newer) & index_keys
    # Non-duplicates: nobody points to them, and they have no answer.
    pointed_to = {r["duplicate_of"] for r in reports if r["duplicate_of"]}
    for query in queries:
        if not query["is_duplicate"]:
            assert query["correct_keys"] == [] and query["key"] not in pointed_to
    # The index carries nothing that could leak the label.
    assert all(set(item) == {"key", "title", "description", "status", "created"} for item in index)
    # Flags and cleaning.
    flags = {q["key"]: q["text_mentions_original"] for q in queries}
    assert flags["JDT-402"] is True and flags["JDT-302"] is False
    assert all(len(r["description"]) <= prepare.MAX_DESCRIPTION_CHARS for r in reports)


def test_keys_and_chains(tmp_path):
    """ "102.0" becomes "JDT-102", and a chain 103 -> 102 -> 101 is one group."""
    reports = prepare.read_reports(small_dataset(tmp_path))
    by_key = {r["key"]: r for r in reports}
    assert by_key["JDT-102"]["duplicate_of"] == "JDT-101"
    assert prepare.find_root("JDT-103", by_key) == prepare.find_root("JDT-101", by_key) == "JDT-101"
    assert prepare.find_root("JDT-602", by_key) == "JDT-602"  # original missing: its own group


def test_same_seed_same_sets(tmp_path):
    """The seed decides everything: the same seed always gives the same sets."""
    path = small_dataset(tmp_path)
    assert build_small(path, seed=42)[1] == build_small(path, seed=42)[1]


def test_frozen_files_are_reused(tmp_path, monkeypatch):
    """Once written, the frozen files are loaded as they are; only --rebuild makes new ones."""
    path = small_dataset(tmp_path)
    for name in ["INDEX_FILE", "TEST_FILE", "TUNING_FILE"]:
        monkeypatch.setattr(prepare, name, tmp_path / f"{name}.json")
    for name, value in [("DUPLICATES_PER_SET", 2), ("NON_DUPLICATES_PER_SET", 2), ("INDEX_SIZE", 10)]:
        monkeypatch.setattr(prepare, name, value)
    monkeypatch.setattr(prepare.build_sets, "__defaults__", (42, 2, 2, 10))

    first = prepare.load_or_build(path)
    monkeypatch.setattr(prepare, "SEED", 7)  # even if the code's seed changed later...
    second = prepare.load_or_build(path)
    assert second == first and second[0]["seed"] == 42  # ...the frozen files win
    third = prepare.load_or_build(path, rebuild=True)
    assert third[0]["seed"] == 7


def test_bm25_search_works_like_jira():
    """Only reports with EVERY query word, best match first, a result limit, and PAY-4002 as one word."""
    items = [
        {"key": "JDT-1", "title": "Card declined at checkout", "description": "PAY-4002 card declined card", "status": "NEW"},
        {"key": "JDT-2", "title": "Card declined", "description": "on the payment page", "status": "NEW"},
        {"key": "JDT-3", "title": "Checkout page is slow", "description": "takes 10 seconds", "status": "NEW"},
    ]
    search = run_eval.make_bm25_search(items)
    assert [r["key"] for r in search("card declined")] == ["JDT-1", "JDT-2"]  # JDT-1 says it more often
    assert [r["key"] for r in search("card declined", max_results=1)] == ["JDT-1"]
    assert [r["key"] for r in search("PAY-4002")] == ["JDT-1"]
    assert search("4002") == []  # PAY-4002 is one word, not two
    assert search("declined slow") == []  # no report has both words
    assert search("  ") == []
    assert set(search("checkout")[0]) == {"key", "summary", "description", "status"}


def query(key, is_duplicate, correct=None):
    """A frozen query as prepare.py writes it."""
    return {"key": key, "title": key, "text": f"text of {key}", "is_duplicate": is_duplicate,
            "correct_keys": correct or [], "text_mentions_original": False}


def saved_row(key, status="done", predicted=None, candidates=None, run_id="R", method="simple"):
    """A saved results row (only the fields the scoring uses)."""
    return {"run_id": run_id, "method": method, "query_id": key, "status": status, "predicted_key": predicted,
            "candidates": candidates or [], "latency_seconds": 2.0, "llm_calls": 1, "tokens": 100}


def test_scoring_counts_and_metrics():
    """Exact TP/FP/WK/FN/TN; a wrong key is wrong; failed counts as wrong; pending is not counted."""
    queries = [query("D1", True, ["O1"]), query("D2", True, ["O2"]), query("D3", True, ["O3"]),
               query("D4", True, ["O4"]), query("D5", True, ["O5"]),
               query("N1", False), query("N2", False), query("N3", False)]
    rows = {
        "D1": saved_row("D1", predicted="O1", candidates=[{"key": "O1"}]),   # TP
        "D2": saved_row("D2", predicted="X", candidates=[{"key": "X"}]),     # WK
        "D3": saved_row("D3"),                                               # FN
        "D4": saved_row("D4", status="failed"),                              # failed duplicate -> FN
        "D5": saved_row("D5", status="pending"),                             # not counted
        "N1": saved_row("N1"),                                               # TN
        "N2": saved_row("N2", predicted="O1"),                               # FP
        "N3": saved_row("N3", status="failed"),                              # failed non-duplicate -> FP
    }
    counts = run_eval.count_outcomes(queries, rows, run_eval.predictions_for("simple", rows))
    assert counts == {"TP": 1, "FP": 2, "WK": 1, "FN": 2, "TN": 1, "failed": 2, "pending": 1}
    scores = run_eval.metrics(counts)
    assert scores["precision"] == 1 / 4  # TP / (TP + FP + WK)
    assert scores["recall"] == 1 / 4  # TP / duplicates counted (D1-D4)
    assert scores["f1"] == pytest.approx(0.25)
    low, high = scores["precision_ci"]
    assert 0 <= low < 0.25 < high <= 1
    assert run_eval.search_recall(queries, rows) == (1, 3)  # D1 found its original; D2, D3 did not


def test_threshold_sweep_uses_only_tuning():
    """The best vector threshold comes from the tuning rows alone."""
    tuning = [query("D1", True, ["O1"]), query("N1", False)]
    rows = {"D1": saved_row("D1", method="vector", candidates=[{"key": "O1", "distance": 0.42}]),
            "N1": saved_row("N1", method="vector", candidates=[{"key": "O9", "distance": 0.48}])}
    threshold, sweep = run_eval.threshold_sweep(tuning, rows)
    assert threshold == 0.45  # flags D1 (0.42) but not N1 (0.48): F1 = 1
    assert len(sweep) == len(run_eval.THRESHOLDS)


@pytest.fixture
def results_in(tmp_path, monkeypatch):
    """Point the results, backups and progress files at a temporary folder; no waiting."""
    monkeypatch.setattr(run_eval, "RESULTS_DIR", tmp_path)
    monkeypatch.setattr(run_eval, "RESULTS_FILE", tmp_path / "results.jsonl")
    monkeypatch.setattr(run_eval, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(run_eval, "RATE_LIMIT_WAIT_SECONDS", 0)
    return tmp_path / "results.jsonl"


def fake_run_query(monkeypatch, answer):
    """Replace run_query; answer(query) returns fields or raises. Returns the list of query ids it got."""
    calls = []

    def fake(method, q):
        """Remember the call, then answer."""
        calls.append(q["key"])
        return answer(q)

    monkeypatch.setattr(run_eval, "run_query", fake)
    return calls


DONE_FIELDS = {"predicted_key": None, "candidates": [], "raw_llm_output": None, "llm_calls": 1, "tokens": 10}


def test_resume_runs_only_unfinished_rows(results_in, monkeypatch):
    """Done rows are skipped, the last row wins, a broken last line is ignored, other run_ids don't count."""
    lines = [saved_row("Q1", status="done"), saved_row("Q2", status="pending"), saved_row("Q3", status="done", run_id="OLD"),
             saved_row("Q4", status="pending"), saved_row("Q4", status="done")]
    results_in.write_text("\n".join(json.dumps(r) for r in lines) + '\n{"run_id": "R", "meth', encoding="utf-8")
    calls = fake_run_query(monkeypatch, lambda q: dict(DONE_FIELDS))
    queries = [query(k, False) for k in ["Q1", "Q2", "Q3", "Q4"]]

    assert run_eval.run_session("simple", "test", queries, "R", pause=0) == "finished"
    assert calls == ["Q2", "Q3"]  # Q1 and Q4 are done in run R; Q3 was only done in another run
    latest = run_eval.latest_rows(run_eval.read_results(), "R")
    assert all(latest[("simple", k)]["status"] == "done" for k in ["Q1", "Q2", "Q3", "Q4"])
    assert len(run_eval.read_results()) == len(lines) + 2  # appended; nothing overwritten; broken line skipped
    assert list((results_in.parent / "backups").glob("results_*.jsonl"))  # a backup was made first


def test_quota_stop_marks_pending_and_stops(results_in, monkeypatch):
    """A rate limit on every key: wait once, retry once, then save 'pending' and stop without trying more rows."""
    def always_limited(q):
        """Fake call that always hits the rate limit."""
        raise GoogleRateLimitError("Error calling model (RESOURCE_EXHAUSTED): 429")

    calls = fake_run_query(monkeypatch, always_limited)
    queries = [query("Q1", False), query("Q2", False)]
    assert run_eval.run_session("agent", "test", queries, "R", pause=0) == "quota"
    assert calls == ["Q1", "Q1"]  # the first try and the one retry after waiting; Q2 never started
    rows = run_eval.read_results()
    assert len(rows) == 1 and rows[0]["status"] == "pending" and "RESOURCE_EXHAUSTED" in rows[0]["error"]


def test_other_errors_pending_then_failed_in_final_pass(results_in, monkeypatch):
    """Other errors are saved as 'pending'; only the --final pass turns them into 'failed'."""
    def broken(q):
        """Fake call that fails like a 504 after all retries."""
        raise RuntimeError("504 DEADLINE_EXCEEDED")

    fake_run_query(monkeypatch, broken)
    queries = [query("Q1", False)]
    run_eval.run_session("simple", "test", queries, "R", pause=0)
    assert run_eval.read_results()[-1]["status"] == "pending"
    run_eval.run_session("simple", "test", queries, "R", final=True, pause=0)
    assert run_eval.read_results()[-1]["status"] == "failed"
    calls = fake_run_query(monkeypatch, lambda q: dict(DONE_FIELDS))
    assert run_eval.run_session("simple", "test", queries, "R", pause=0) == "nothing to do"  # failed is final
    assert calls == []


def frozen_inputs(tmp_path, monkeypatch):
    """Tiny frozen files, so build_manifest has something to hash."""
    files = {}
    for name in ["index", "test", "tuning"]:
        files[name] = tmp_path / f"{name}.json"
        files[name].write_text("{}", encoding="utf-8")
    monkeypatch.setattr(run_eval, "FROZEN_FILES", files)
    about = {"dataset": "d", "dataset_sha256": "abc", "seed": 42, "items": []}
    return {"index": about, "test": about, "tuning": about}


def test_run_id_changes_with_settings_but_not_git(tmp_path, monkeypatch):
    """A setting that changes results gives a new run_id; a new git commit does not."""
    frozen = frozen_inputs(tmp_path, monkeypatch)
    first = run_eval.build_manifest(frozen)["run_id"]

    monkeypatch.setattr(run_eval, "git_info", lambda: ("another-commit", True))
    assert run_eval.build_manifest(frozen)["run_id"] == first

    monkeypatch.setattr(run_eval.config, "DUPLICATE_DISTANCE_CUTOFF", 0.55)
    assert run_eval.build_manifest(frozen)["run_id"] != first
