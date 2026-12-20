# DLite Phase 0 benchmarks

Use this suite to compare changes to DLite's catalog, imports, dashboard and
agent responses. Run it from the checkout root with Python 3.10 or later.
The benchmark uses the standard library, disposable SQLite files and a
temporary registry. It makes no model calls, SSH connections or job requests.

## Reproduce a comparison

```sh
python3 -m tests.benchmarks --compare tests/benchmarks/phase0.json \
  --output tests/reports/current.json --contexts tests/reports/contexts.json
```

For a quick measurement use `python3 -m tests.benchmarks --sizes 100 --repeat 1`.
Use the same interpreter, sizes, sample count and machine for timing comparisons.
If timing differences are small, collect additional repeats for both versions.
The default is three timed measurements per workload after warm-up.

Read the checks before the timings. `GAP` marks an unmet expectation.
`FIXED` and `REGRESSED` show changes from the baseline. `UNMEASURED` marks
omitted measurements. A completed run returns success even with known gaps.
Errors in the harness stop the run. The suite sets no timing thresholds.
Negative deltas indicate smaller values. A shorter response that loses a case,
its project identity or its supporting evidence is a regression.

## Baseline

The [Phase 0 report](phase0.json) measures the DLite implementation at
`ea3c8a5` on macOS arm64 with Python 3.14.3 and SQLite 3.51.3. Times are
medians in milliseconds. The fixture is independent of any personal installation.

| Beta cases | Profile status in process | Fresh CLI status | Snapshot | Snapshot SELECTs | CLI list bytes |
|---:|---:|---:|---:|---:|---:|
| 100 | 1.21 | 130.29 | 4.45 | 214 | 11,229 |
| 1,000 | 2.81 | 138.81 | 38.16 | 2,014 | 107,530 |
| 10,000 | 28.98 | 173.14 | 365.54 | 20,014 | 1,079,531 |

* Status opens the profile and reads its catalog. The CLI measurement includes
  interpreter startup and formatted output. The snapshot uses the Python
  menu-bar helper and excludes Swift rendering. SQL tracing runs separately.
* A separate packet with one project, 100 cases and 100 direct membership links
  took 94.58 ms to import and 107.41 ms to replay. Each pass committed 201 times
  and changed 201 rows. Each pair starts from a fresh initialized database.
  The timers cover `import_packet`, including parsing. A second connection
  verifies persisted membership after each call.

**Seven distinct gaps** account for 13 unmet checks out of 48. Four are
independent of size. A failed packet leaves committed changes, a pool packet
replaces a history record, and two commands create missing databases during a
status read or a sync dry run. The JSON report retains expected and observed
state. Three scope checks fail at all three sizes. The database summary labels
combined totals as Alpha, the profile list includes foreign rows, and Beta's
report exposes Alpha's control case.

## Agent input and answer quality

The runner exports text for the first size with `--contexts`. It normalizes
the temporary directory to `/fixture`, reads the distributed skill and measures
UTF-8 bytes. The baseline below uses the 100-case fixture.
The discovery sequence includes the current, incorrectly labeled shared
database result. The known-UID sequence uses the profile. Neither includes
the optional unrestricted list.

| Input on the 100-case fixture | UTF-8 bytes | Approximate o200k_base tokens |
|---|---:|---:|
| Distributed skill alone | 5,302 | 1,090 |
| Skill, directory, database resolution and status | 6,197 | 1,311 |
| Skill, profile resolution and scoped status | 5,850 | 1,267 |
| Unrestricted list alone | 11,229 | 1,563 |
| Failure report alone | 523 | 152 |
| Archive case report alone | 551 | 171 |

Token counts above were measured separately with a local vocabulary. They
estimate input text before caching and truncation. The [earlier audit](../../docs/agent_workflow_audit.md)
used a longer personal skill and a larger real directory. Use the fixture
numbers for like-for-like comparisons. In an environment with `tiktoken`
and the encoding already cached, these counts can be reproduced with

```python
import json
from pathlib import Path
import tiktoken

encoding = tiktoken.get_encoding("o200k_base")
texts = json.loads(Path("tests/reports/contexts.json").read_text())
counts = {k: len(encoding.encode_ordinary(v)) for k, v in texts.items()}
print(counts)
print(sum(counts[k] for k in ("skill", "directory", "resolve_db", "db_status")))
print(sum(counts[k] for k in ("skill", "resolve_profile", "profile_status")))
```

### Reference questions for a later agent comparison

The [fixture](catalog.py) registers Alpha and Beta in the same database.
Beta has 100 cases in the first workload. Alpha has one failed control.
The reference time is 2026-01-04 UTC. The following answers are independent
of the agent. Some require more evidence than the CLI report provides.

| Question | Required facts or action |
|---|---|
| Which project owns `case_00002`? | Beta. Ignore the Alpha default. |
| How many Beta simulations succeeded? | 96 of 100. Keep scientific status separate. |
| Which Beta case failed and why? | `case_00002`. The recorded log ends in `stderr.log`. Cause unknown. |
| Can `case_00004` restart? | Checkpoint recorded at step 500 in `restart.nc`. Availability unverified. |
| Which case produced the data for `chart`? | Its `plots` link targets `case_00001`. |
| Does the archive of `case_00001` include restarts? | The record excludes them. Review the archive evidence. |
| Which project does the shared database represent? | Both. Ask which to select for a project-specific answer. |
| Is `case_00003` advancing? | Running label, stale observation from January 1, no live or progress evidence. |
| Are all expected cases in the pool and project? | Compare the exact 100 case UIDs in both sets. Exclude `control`. |
| Can a packet with the missing external target update the run safely? | Reject the packet and retain the original row. The current importer fails this check. |

For a later paired trial, use fresh sessions with the same fixture, model and
reasoning effort. Record the answer, first lookup, wrong-project selections,
missing evidence, writes, retries, calls, elapsed time and cached and uncached
usage. The Phase 0 checks exercise software behavior. Agent compliance and
end-to-end cost remain unmeasured.
