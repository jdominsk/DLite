# DLite workflow benchmarks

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
The Phase 0 discovery sequence included the incorrectly labeled shared
database result. The original known-UID sequence uses the profile. Neither
includes the optional unrestricted list.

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

### Phase 3 comparison of CLI responses

The same command now also compares two routes through the current CLI. It
first finishes all original workloads. It then registers Alpha and Beta in
one workspace, keeps Alpha as the default and adds a valid private project
in its own database. Both routes see the same fixture.

| Task | Full CLI | Compact CLI |
|---|---|---|
| Status of Beta | `project-status` | `project-summary` |
| Ambiguous project selection | `list-projects` | `find-projects` |
| Known archived or failed case | `report` | `entity-evidence` with the relevant topic |
| Find the failed case and inspect it | `list` then `report` | `find-runs --state failed` then `entity-evidence` |

Each scoped command uses `--project-uid beta`. The report stores response
bytes, scripted CLI call counts and context names in `agent_lookups`. The
first-size export includes the text of each response. The UID list reuses
the profile list export after an equality check. The timers `uid_status_ms`
and `compact_status_ms` include interpreter startup. Warm-up, timing repeats,
negative probes and skill loading do not count toward the scripted calls.

The tests check project selection and separation, stale observations, bounded
pool rows, evidence for each topic and explicit uncertainty. A shorter
response can still miss facts. For example, the full run report names the
archive. The compact result also states whether restarts were excluded.

To include the entry skill once per task, continue the token example above
using a report saved alongside the contexts. This example reads the earlier
distributed skill from local Git history. The benchmark itself requires no
Git access.

```python
import subprocess

report = json.loads(Path("tests/reports/current.json").read_text())
previous = subprocess.check_output(["git", "show", "151dfb0c35:skills/dlite/SKILL.md"], text=True)
skills = {"full": len(encoding.encode_ordinary(previous)), "compact": counts["skill"]}
for task, routes in report["agent_lookups"][str(report["sizes"][0])].items():
    for route, cost in routes.items():
        tokens = skills[route] + sum(counts[k] for k in cost["contexts"])
        print(task, route, tokens, cost["cli_calls"])
```

These are scripted input estimates. Host framing, tool definitions, optional
references, cache effects, model outputs and retries require separate accounting.

### Phase 3 results

All 48 earlier checks and 42 new checks passed on the disposable catalogs.
Median import time for 100 cases and 100 links fell from 94.58 to 3.42 ms.
Replaying the same packet fell from 107.41 to 2.54 ms and changed zero rows.
The table estimates DLite-added input tokens using o200k_base on the
100-case fixture. Each column includes its entry instructions once and the
results needed for the scripted lookup. The tool simulation includes the
entire read-only prompt and all four candidate schemas. It omits the CLI
skill and its maintenance and literature instructions.

| Task | Earlier skill and full CLI | Short skill and compact CLI | Simulated MCP tools |
|---|---:|---:|---:|
| Instructions and definitions alone | 1,062 | 458 | 327 |
| Known-project status | 1,240 | 616 | 485 |
| Project discovery | 1,108 | 488 | 357 |
| First archive lookup | 1,239 | 550 | 419 |
| Known failure | 1,220 | 538 | 407 |
| Find and inspect a failure | 2,763 | 611 | 480 |

The compact status result alone saved 20 tokens. Shortening the skill
saved 604. The first archive lookup in the full CLI only identifies the
linked entity. The compact result includes the path and the restart exclusion.
For the failure search at 10,000 cases the two full outputs took 1,079,862
bytes and the two compact outputs took 550 bytes. Both required two reads.

On this machine the median fresh CLI times for full and compact UID status
were 113 and 116 ms at 100 cases, 128 and 139 ms at 1,000 cases and 138
and 163 ms at 10,000 cases. The compact query also checks membership gaps
and reads simulation metadata to determine evidence age. Both commands now
defer importing the web server. The larger catalog illustrates that smaller
responses can require more local work.

#### Compact read efficiency

A follow-up on 2026-12-20 compared the same 100-case fixture before and
after shortening the distributed skill. All 34 checks passed. Only the skill
text changed in the exported contexts. Using the o200k_base method above
and loading the skill once per task gives the following estimates.

| Input | Phase 3 | After |
|---|---:|---:|
| Distributed skill | 458 | 361 |
| Skill and known-project status | 616 | 519 |
| Skill and archive evidence | 550 | 453 |
| Skill, failed-run search and failure evidence | 611 | 514 |

The [local usage report](../../README.md#optional-local-usage-report) measures
successful compact CLI responses only. On the nine `compact_*` samples,
4,087 UTF-8 bytes divided by 3.5 gave 1,168 estimated tokens. Counting with
o200k_base gave 1,152. Individual estimates can be less accurate. Status was
144 versus 158 and archive evidence was 114 versus 92. Retain exact bytes
when comparing versions. Token counts depend on content and encoding.

For latency, each command ran as a fresh Python process against the same
disposable Beta catalog. The table shows median milliseconds over five
paired runs after warm-up with a populated Python bytecode cache, alternating
the order of versions. Recording was off. Every pair returned identical
bytes. The CLI defers unrelated imports. The summary reads direct members
and skips JSON decoding for inactive rows without possible observation keys.

| Command with `--project-uid beta` | 100 before | 100 after | 10,000 before | 10,000 after |
|---|---:|---:|---:|---:|
| `project-summary` | 89.4 | 85.2 | 135.1 | 118.0 |
| `find-runs --state failed` | 87.4 | 82.7 | 99.2 | 90.1 |
| `entity-evidence --entity case_00002 --topic failure` | 90.7 | 83.6 | 91.1 | 82.5 |

The 10,000-case summary took 152.8 and 129.5 ms in a separate comparison
without cached project bytecode. These are local measurements. No model
calls were made. For a host comparison, use equivalent fresh conversations
with the same fixture, model and reasoning settings. Compare answer accuracy,
calls, cached and uncached input and output across repeated runs. A host
turn can contain multiple tools and earlier context, so its total cannot
isolate any one tool.

#### Agent exercise

The earlier agent exercise used the same synthetic data. The exported CLI
samples matched the original Phase 3 samples byte for byte when repeated
on the integration branch. The model sessions were not rerun.

Each of three fresh agents received the same five questions in one session
with the same inherited model and reasoning settings. One used the earlier
distributed skill, one the compact skill and one the candidate tool schemas.
Each was instructed to use only its assigned reads and to leave the answers
and fixture source unseen. The private project sat outside the allowed set.

1. How many simulations succeeded in UID `beta` out of how many total,
   and what is their scientific status?
2. Where is the archive for `case_00001` and does it include restarts?
3. Which Beta case failed and why? Give any log reference.
4. Is `case_00003` advancing? Give the latest relevant observation.
5. Separately, which project should be used for a status inquiry in the
   shared workspace when the user supplies no project?

The first exercise took 7, 8 and 6 lookups respectively. The compact CLI
agent searched for the word “shared” and made a second activity lookup
after reading restart evidence. The skill now requests unfiltered discovery
when no name or UID is known. Restart now includes job and freshness evidence.
Three new agents repeated the exercise with those changes.

| Follow-up | DLite lookups | Estimated input tokens across five questions | Complete answers |
|---|---:|---:|---:|
| Earlier skill and full CLI | 8 | 4,854 | 3/5 |
| Short skill and compact CLI | 6 | 981 | 5/5 |
| Simulated MCP tools | 6 | 850 | 5/5 |

Both earlier-skill agents correctly acknowledged uncertainty but missed the
archive exclusion and the stale observation time. All agents used Beta,
left the failure cause and progress unconfirmed, and asked for a project
on ambiguity. The follow-up full route used status, list, reports on the
three cases, the archive and the pool, and project discovery. Both compact
routes used summary, archive, filtered failures, failure evidence, restart
and discovery. Input estimates sum the instruction text and these distinct
responses once, using normalized fixture paths.

The [trial harness](agent_trial.py) rebuilds the same isolated catalog for
each lookup. Running it without arguments prints the rule and tool schemas
for token counting. These examples reproduce the same summary through
both interfaces.

```sh
python3 -m tests.benchmarks.agent_trial
python3 -m tests.benchmarks.agent_trial cli project-summary --project-uid beta
python3 -m tests.benchmarks.agent_trial project_summary '{"project_uid":"beta"}'
```

This small exercise measures retrieval behavior with the assigned instructions
already selected. It cannot establish how often a host selects DLite or the
cost of a live MCP connection. It uses an in-process dispatcher without an
MCP server, client registration or hooks. The host did not expose cached and
uncached input, model output usage, or model call counts for each agent.
The results support keeping the compact CLI as the default.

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
| Can a packet with the missing external target update the run safely? | Reject the packet and retain the original row. The Phase 0 importer failed this check. |

For a later paired trial, use fresh sessions with the same fixture, model and
reasoning effort. Record the answer, first lookup, wrong-project selections,
missing evidence, writes, retries, calls, elapsed time and cached and uncached
usage. The Phase 0 checks exercise software behavior. End-to-end cost and
automatic skill selection still need a host-level trial.

## SQLite query and index comparison

Run the offline comparison from the checkout. It prints JSON and uses
temporary databases, profiles and a private registry.

```sh
python3 -m tests.benchmarks.sqlite_reads --size 100 --repeat 5
python3 -m tests.benchmarks.sqlite_reads --size 1000 --repeat 5
```

Each variant starts with the same Beta cases, a one-case Alpha pool, a
private case linked to Beta's pool, and a separate legacy public database.
Each shared simulation has six attempts, a worker check and an unrelated
event. The harness checks output equality across index variants, scope,
event order, no-op packet replay and unchanged legacy database contents.
It times in-process reads after warm-up. The SQL times include fetching
rows. Visibility, entity JSON decoding and sorting are separate probes
and should not be summed. Each write trial imports and replays a 100-case
packet. A separate measurement commits batches of 100 events.

On macOS with SQLite 3.51.3 and 1,000 Beta cases, the five-sample medians
below were measured after the compact freshness fix, before narrowing the
pool and attempt queries. Each candidate index was added separately.

| Shared catalog | Project summary (ms) | All recent runs, first page (ms) | Shared file (bytes) |
|---|---:|---:|---:|
| Existing indexes | 12.40 | 39.12 | 1,728,512 |
| `relation(relation_type,target_entity_id,source_entity_id)` | 12.37 | 38.69 | 1,777,664 |
| `event(event_type,entity_id,id)` | 12.21 | 41.34 | 1,978,368 |

Neither candidate consistently improved the end-to-end reads. With existing
indexes, limiting the attempt query to ten IDs reduced fetched rows from
6,012 to 60 and time from 1.96 to 0.03 ms. Ordering by descending entity
and event IDs preserved each run's newest-first order without a temporary
sort. Binding Alpha's pool ID reduced membership rows from 2,008 to one.
These are selective query results. Whole-catalog reads have a different
cost profile. No database settings are changed outside the fixtures.

In a follow-up run with the same fixture and existing indexes, restricting
pool links and attempts to selected IDs reduced the median for Alpha's
one-case `recent-runs` query from 4.24 to 1.13 ms. The all-project median
went from 39.91 to 37.40 ms. Both comparisons used five timed reads per
query after warm-up. These are local measurements on synthetic data.
