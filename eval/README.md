# Evaluation (Phase 7)

Measures how well TriageBot finds duplicate bug reports, honestly. Three methods run on the same
queries, the same index and the same model:

| Method | What it is | Gemini calls per query |
|---|---|---|
| `vector` | Vector search only: the closest report counts as a duplicate if it is closer than a threshold | 0 |
| `simple` | The bot's Phase 3 version: vector search + cutoff + the LLM judge | 0-1 |
| `agent` | The bot's Phase 6 version: the LLM chooses its own searches, then the same judge | up to `MAX_TOOL_CALLS` + 1 |

`simple` and `agent` run the **real** `graph.find_duplicate()`. The eval only swaps a few functions at
runtime (like the tests' monkeypatch): vector search uses `eval/data/chroma`, the agent's Jira keyword
tool becomes a BM25 search over the eval index (every query word must match, like Jira), and Jira's
HTTP client refuses every request. The bot's own files are not changed.

## Data

`eval/data/eclipse_jdt.csv` from [logpai/bughub](https://github.com/logpai/bughub) (folder `JDT`):
45,296 Eclipse JDT bug reports (2001-2013), 7,688 marked as duplicates. The repository has no licence
file, so the data stays local (`eval/data/` is git-ignored). Download:
https://raw.githubusercontent.com/logpai/bughub/master/JDT/eclipse_jdt.csv

## Files

| File | What it is |
|---|---|
| `prepare.py` | Builds the frozen inputs once (no LLM calls) |
| `run_eval.py` | Runs a method (saving every query at once), or prints the report |
| `data/index.json` | The ~1,000 reports that play "issues already in Jira" (no labels in it) |
| `data/queries_test.json` | TEST queries: 50 duplicates + 50 non-duplicates. The final numbers come from these only |
| `data/queries_tuning.json` | TUNING queries: 50 + 50 more. Thresholds and any change ideas come from these only |
| `data/chroma/` | The eval's own vector index (the bot's `data/chroma` is never touched) |
| `results/results.jsonl` | Every result, one JSON line per (run, method, query) attempt. Append-only |
| `results/manifest_<run_id>.json` | What a run used: seed, dataset version, sizes, model, settings, prompt and code hashes, git commit |
| `results/progress.md` | Done / pending / failed per method and set, and when it last ran |
| `results/report.txt` | The last report (the same text `report` prints) |
| `results/errors.csv` | Every wrong or failed answer, both sets, all methods |
| `results/backups/` | A copy of `results.jsonl` from before each session |

## How the sets are built (fixed before anything ran)

- Seed 42. Keys look like `JDT-6160`. Query text = title + description (cut to 1,500 characters).
- **Duplicate queries:** marked duplicates whose original is in the file and older; at most one per
  duplicate group. **Non-duplicate queries:** not marked, and no report points to them. Both are
  sampled randomly. Sampled rows are never dropped or swapped, however hard, short or odd they are.
- A duplicate is answered correctly only with a correct key: any OLDER report of its group.
- **Index:** every older member of each duplicate query's group, then random reports up to ~1,000.
  Never a query, never a newer member of a query's group, never the Resolution or "duplicate of" field.
- A few queries name their original's bug number in their own text. They are kept and counted
  (`text_mentions_original`).

## Running it (in this order)

```
python eval/prepare.py                         # once: frozen files + eval index (no LLM)
python eval/run_eval.py vector --set tuning    # no LLM: picks the vector threshold
python eval/run_eval.py vector                 # no LLM: TEST set
python eval/run_eval.py simple                 # Gemini: about 60-100 calls
python eval/run_eval.py agent                  # Gemini: about 250-400 calls
python eval/run_eval.py simple --final         # last retry pass for anything still pending
python eval/run_eval.py agent --final
python eval/run_eval.py report                 # no LLM: the table, report.txt and errors.csv
```

`--set` is `test` by default. `--pause 4` is the wait between Gemini queries.

## Status values and resuming

- **done:** finished. Never run again (unless you ask for it on purpose).
- **pending:** not finished yet: never tried, or stopped by a rate limit, a network problem or another
  error. The next run tries it again.
- **failed:** still failing in the `--final` pass. Counted as wrong (a failed duplicate as a miss, a
  failed non-duplicate as a false alarm) and shown in its own column.

Every attempt appends one row; the **last row** for a (run, method, query) is its current status.
**To resume, run the same command again.** It skips done (and failed) queries. That works after a
crash, Ctrl+C, a rate limit or a new day. When every API key is rate-limited, the run waits 65 seconds
once (per-minute limits reset), then stops cleanly and tells you to come back after the daily reset.
A half-written last line from a crash is ignored.

## run_id: results from different settings are never mixed

`run_id` is a hash of everything that can change the results: dataset version, seed, frozen inputs,
model, `MAX_TOOL_CALLS`, `DUPLICATE_DISTANCE_CUTOFF`, `DUPLICATE_CANDIDATES`, the prompts, the
`triagebot/` code and `EVAL_HARNESS_VERSION` in `run_eval.py` (bump it when you change how queries are
run). If any of these change, the next run starts a new run_id and the old rows are kept but ignored.
The git commit is saved in the manifest for reference only, so committing docs or tests never restarts
an eval. `report --run-id <id>` shows an older run.

## Re-computing the numbers (costs no quota)

`python eval/run_eval.py report` reads only `results.jsonl`. Run it any time, as often as you like.
It prints TP, FP, WK (duplicate flagged with the wrong key), FN, TN, failed and pending per method,
then precision and recall with 95% Wilson intervals, F1, recall@5 (did the search find the correct
report at all), average latency, LLM calls and tokens per query. With ~100 queries, small gaps are noise.

## Honesty rules

- The seed and the sampling rules never change after seeing results.
- Never tune prompts, thresholds or code on TEST queries. Use TUNING rows (also in `errors.csv`).
- If a result looks bad, write down what you'd change and why, decide, then re-run everything under the
  new run_id and report the before and after numbers.
